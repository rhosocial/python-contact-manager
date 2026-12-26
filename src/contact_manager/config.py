"""Runtime configuration, loaded from environment variables with .env fallback.

Every deployment value is named ``<BRAND>_CONTACT_<FIELD>`` (rule 5 of
deploy/CONFIGURATION-POLICY.md).  ``<BRAND>`` is not compiled in: the bootstrap
``APP_BRAND`` (default ``RHOSOCIAL``) is read in exactly one place,
:meth:`EnvironmentNames.from_environment`, and every other name is composed
from it — a deployer running under ``APP_BRAND=ACME`` reads
``ACME_CONTACT_…`` without patching code.

The pre-brand spelling ``CONTACT_<FIELD>`` is still read, through the same
accessor, as a one-release alias: the branded name wins when both are set, an
alias use is logged once, and the alias is removed in the next release.

Five groups:

* database connection — ``<BRAND>_CONTACT_DB_*`` (including the schema name)
* bearer token for local callers — ``<BRAND>_CONTACT_TOKEN`` / ``…_TOKEN_FILE``
* remote server — ``<BRAND>_CONTACT_BIND_*``, ``…_PUBLIC_URL``
* identity system — ``<BRAND>_CONTACT_IDENTITY_*``
* standalone sign-in — ``<BRAND>_CONTACT_WEB_*`` (only read in ``local`` mode)

The identity selector is the strict one: ``…_CONTACT_IDENTITY_SYSTEM`` names
exactly one system, and supplying the coordinates of the other is an error
rather than something to ignore.  A process that holds both can be switched
per request by accident, and no request may choose its own identity system.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import StrEnum
from functools import cache, lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from rhosocial.activerecord.backend.errors import DatabaseError
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.activerecord.logging.defaults import get_default_logging_config
from rhosocial.activerecord.logging.formatter import ActiveRecordFormatter

from .errors import ConfigurationError

log = logging.getLogger(__name__)

#: The brand a deployment runs under when it says nothing.  Not compiled in:
#: ``APP_BRAND`` selects it, and every name below is composed from that value.
DEFAULT_BRAND = "RHOSOCIAL"

#: The application segment of every environment name this service owns.
APP_FIELD_CODE = "CONTACT"

#: Field names, not variable names.  The brand and the application segment are
#: composed onto them in :class:`EnvironmentNames`, so this is the one place a
#: field is spelled and every reader gets the deployment's own prefix.
DB_FIELDS = (
    "DB_HOST",
    "DB_PORT",
    "DB_NAME",
    "DB_USER",
    "DB_PASSWORD",
)

#: The PostgreSQL schema every table of this deployment lives in.  One schema
#: per application keeps contact-manager and schedule-manager disjoint even when
#: they share a database, and it is what qualifies both this service's own DDL
#: and the identity tables it imports from ``rhosocial.user``.  A default, not a
#: required value: a single-team install gets ``cm`` without saying anything.
DB_SCHEMA_FIELD = "DB_SCHEMA"
DEFAULT_DB_SCHEMA = "cm"

TOKEN_FIELDS = ("TOKEN_FILE", "TOKEN")

SERVER_FIELDS = (
    "BIND_HOST",
    "BIND_PORT",
    "PUBLIC_URL",
    "ALLOWED_HOSTS",
    "ALLOWED_ORIGINS",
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


# ── Environment names ────────────────────────────────────────────────────────
#
# Rule 5 of deploy/CONFIGURATION-POLICY.md: every variable this family reads is
# ``<BRAND>_<APP>_<FIELD>``, and ``<BRAND>`` is not compiled in.  ``APP_BRAND``
# (default ``RHOSOCIAL``) is the one bootstrap value; it is read here and
# nowhere else, and every other name is composed from it.  A deployment that
# has not adopted a brand keeps reading the names it always read, because the
# pre-brand spelling remains an alias for one release.


@dataclass(frozen=True)
class EnvironmentNames:
    """The environment names of one deployment, composed from its brand.

    The brand is a value, not an argument threaded through every reader: once
    :meth:`from_environment` has chosen it, every key this service reads is
    :meth:`branded` or :meth:`legacy` away, so a caller cannot read one
    brand's name with another brand's prefix.

    The alias is a deliberate one-release bridge.  :meth:`value` tries the
    branded name first and falls back to ``CONTACT_<FIELD>`` only when the
    branded one is absent *or empty*: a compose file that passes
    ``${VAR:-}`` must not blank out a value an existing ``.env`` still holds.
    """

    brand: str = DEFAULT_BRAND

    @classmethod
    def from_environment(cls) -> EnvironmentNames:
        """Read ``APP_BRAND`` once, for one configuration read."""
        _ensure_env_loaded()
        brand = (os.environ.get("APP_BRAND") or "").strip()
        return cls(brand=brand or DEFAULT_BRAND)

    def branded(self, field: str) -> str:
        """``<BRAND>_CONTACT_<FIELD>``: the name the platform owns."""
        return f"{self.brand}_{APP_FIELD_CODE}_{field}"

    def legacy(self, field: str) -> str:
        """``CONTACT_<FIELD>``: the alias this rename ships for one release."""
        return f"{APP_FIELD_CODE}_{field}"

    def value(self, field: str) -> str | None:
        """Read one deployment value: branded first, aliased only as a fallback."""
        value = os.environ.get(f"{self.brand}_{APP_FIELD_CODE}_{field}")
        if value:
            return value
        alias = os.environ.get(f"{APP_FIELD_CODE}_{field}")
        if alias:
            _report_legacy(self.legacy(field), self.branded(field))
            return alias
        return value

    def read(self, field: str, fallback: str = "") -> str:
        """The value, or ``fallback`` when the deployment said nothing."""
        value = self.value(field)
        return fallback if value is None else value


@cache
def _report_legacy(alias: str, branded: str) -> None:
    """Say once per process that an alias still answers.

    Once, not per read: this module is consulted on every pool creation and
    every server start, and a warning repeated there would be noise rather than
    a migration reminder.  ``lru_cache`` rather than a module flag: a flag
    needs ``global``, and the cache is keyed by what was reported.
    """
    log.warning(
        "%s is deprecated; set %s instead. The alias is removed in the next "
        "release.",
        alias,
        branded,
    )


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
    JSON envelope the CLI contract promises on stdout.
    ``<BRAND>_CONTACT_LOG_LEVEL`` overrides.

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
    raw = EnvironmentNames.from_environment().read("LOG_LEVEL", "WARNING").upper()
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
    except ImportError:  # pragma: no cover - models not importable yet
        return
    for model in MODELS:
        getter = getattr(model, "get_logging_config", None)
        if getter is None:
            continue
        try:
            config = getter()
        except Exception:  # pragma: no cover - defensive  # noqa: BLE001, S112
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



def _require(names: EnvironmentNames, fields: tuple[str, ...], *, what: str) -> None:
    missing = [names.branded(field) for field in fields if not names.value(field)]
    if missing:
        raise DatabaseError(
            f"Missing {what}: "
            + ", ".join(missing)
            + ". Set them in the environment, or in the .env file next to the "
            "project root. When opencode injects them via mcp.environment, "
            "a {env:VAR} entry is only substituted when VAR is exported in "
            "the shell that launched opencode."
        )


def get_schema_name() -> str:
    """The PostgreSQL schema this deployment owns (``…_CONTACT_DB_SCHEMA``).

    Named once here and used by three readers that must agree: the backend
    configuration (which qualifies every SQL object reference), the DDL
    (which qualifies the tables and the foreign keys between them), and the
    provisioning migration.  An empty value means "no schema": name resolution
    falls back to the connection's ``search_path``, which is right for a
    single-schema development database.
    """
    return EnvironmentNames.from_environment().read(DB_SCHEMA_FIELD, DEFAULT_DB_SCHEMA).strip()


def get_db_config() -> PostgresConnectionConfig:
    """Get database connection config from environment variables."""
    names = EnvironmentNames.from_environment()
    _require(names, DB_FIELDS, what="database configuration")
    return PostgresConnectionConfig(
        host=names.read("DB_HOST"),
        port=int(names.read("DB_PORT")),
        database=names.read("DB_NAME"),
        username=names.read("DB_USER"),
        password=names.read("DB_PASSWORD"),
        default_schema=get_schema_name() or None,
    )


def get_token() -> str | None:
    """Return the bearer token for a local caller, or ``None`` if none is set.

    ``<BRAND>_CONTACT_TOKEN_FILE`` is preferred over ``…_TOKEN`` when both are
    present: the file can be chmod 600, whereas a value exported into the
    environment is visible in ``/proc/<pid>/environ`` and to anything that can
    read the shell.  Neither should ever be committed — put the token in the
    client's own config, and have opencode substitute ``{env:VAR}``.
    """
    names = EnvironmentNames.from_environment()
    path = names.value("TOKEN_FILE")
    if path:
        resolved = Path(path).expanduser()
        if not resolved.exists():
            raise DatabaseError(
                f"{names.branded('TOKEN_FILE')} points at a missing file: {resolved}"
            )
        token = resolved.read_text(encoding="utf-8").strip()
        if not token:
            raise DatabaseError(f"{names.branded('TOKEN_FILE')} is empty: {resolved}")
        return token
    token = (names.value("TOKEN") or "").strip()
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
    #: Note: with ``<BRAND>_CONTACT_WORKERS > 1`` every worker opens its own
    #: pool, so the server needs ``workers * max_size`` connections in total.


def get_pool_config() -> PoolConfigValues:
    names = EnvironmentNames.from_environment()
    try:
        return PoolConfigValues(
            min_size=int(names.read("POOL_MIN", "1")),
            max_size=int(names.read("POOL_MAX", "10")),
        )
    except ValueError as e:
        raise DatabaseError(
            f"Invalid {names.branded('POOL_MIN')}/{names.branded('POOL_MAX')}: {e}"
        ) from e


def apply_cli_defaults() -> None:
    """Defaults a CLI process wants, applied before anything reads them.

    A CLI invocation is short-lived and uses one connection, so pool warmup
    would only cost an extra connect.  Only a deployment that said nothing gets
    the CLI default: an operator who set the pool minimum keeps their value,
    under either the branded name or the legacy alias.
    """
    names = EnvironmentNames.from_environment()
    if names.value("POOL_MIN") is None:
        os.environ[f"{names.brand}_{APP_FIELD_CODE}_POOL_MIN"] = "0"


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
    them.  ``<BRAND>_CONTACT_PUBLIC_URL`` must be the externally reachable
    URL — it is what gets published as the resource identifier (see
    :class:`IdentityConfig`) and therefore what access tokens are bound to.
    """
    names = EnvironmentNames.from_environment()
    return ServerConfig(
        bind_host=names.read("BIND_HOST", "127.0.0.1"),
        bind_port=int(names.read("BIND_PORT", "8000")),
        public_url=names.read("PUBLIC_URL", "http://127.0.0.1:8000"),
        allowed_hosts=_split_list(names.read("ALLOWED_HOSTS")),
        allowed_origins=_split_list(names.read("ALLOWED_ORIGINS")),
    )


def get_worker_count() -> int:
    """Uvicorn worker processes. One worker is a single event loop on one core.

    ``<BRAND>_CONTACT_WORKERS`` raises that ceiling; each worker opens its own
    pool, so the server needs ``workers * <BRAND>_CONTACT_POOL_MAX``
    connections in total.
    """
    names = EnvironmentNames.from_environment()
    try:
        workers = int(names.read("WORKERS", "1"))
    except ValueError:
        workers = 1
    return max(1, workers)


def get_uvicorn_log_level() -> str:
    """The uvicorn log level, ``<BRAND>_CONTACT_UVICORN_LOG_LEVEL``.

    Separate from ``…_CONTACT_LOG_LEVEL``: this one is uvicorn's own setting,
    read before the process serves anything, and it has to be a level uvicorn
    knows rather than the name :func:`configure_logging` would resolve.
    """
    return EnvironmentNames.from_environment().read("UVICORN_LOG_LEVEL", "warning")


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
# ``<BRAND>_CONTACT_IDENTITY_*`` block every member of this family reads; only
# the application segment changes between applications, so an operator moving
# between them reads the same shape of key.

#: The mode selector and the coordinates of the ``agentplane`` mode.  Listed as
#: one tuple because a deployment may set none or all of them, never a subset.
IDENTITY_FIELDS = (
    "IDENTITY_SYSTEM",
    "IDENTITY_OAUTH_ISSUER",
    "IDENTITY_OAUTH_AUDIENCE",
    "IDENTITY_OAUTH_JWKS_URI",
    "IDENTITY_RESOURCE",
    "IDENTITY_ACCESS_COOKIE",
)

#: Keys that only exist for the ``agentplane`` mode.  Setting one of them under
#: ``local`` is a configuration error, not something to ignore: it describes a
#: console deployment whose tokens this process would not verify.
OAUTH_FIELDS = IDENTITY_FIELDS[1:]

#: Keycloak's JWKS lives at this fixed path below the realm; the issuer plus
#: this suffix is the default, so a console deployment normally names only the
#: issuer.
JWKS_PATH = "/protocol/openid-connect/certs"

#: The audience the shared authorization server binds tokens for this
#: application.  One per application; every service in the family has its own.
DEFAULT_IDENTITY_AUDIENCE = "contact"

#: The browser cookie carrying the shared access token in ``agentplane`` mode.
#: The same name user_app sets, so the management page verifies it locally
#: with this service's existing JWKS verifier -- no request path round trip.
DEFAULT_IDENTITY_ACCESS_COOKIE = "RHOSOCIAL_ACCESS"


class IdentitySystem(StrEnum):
    """The identity system a deployment selected for its whole lifetime.

    ``local``
        This service signs people in itself: ``rhosocial.user`` owns the
        ``users`` / ``user_infos`` / ``password_auths`` / ``local_tokens``
        tables in this deployment's schema, the browser carries a signed
        host-only session cookie, and MCP callers present an opaque local
        token.  Nothing outside the process is consulted.

    ``agentplane``
        A central OAuth 2.1 authorization server issues short-lived JWTs; every
        service verifies them locally against its JWKS.  There is no local
        account table on the request path — the row owner is the token's ``sub``.
    """

    LOCAL = "local"
    AGENTPLANE = "agentplane"

    @classmethod
    def parse(cls, value: str, *, setting: str = "") -> IdentitySystem:
        """Read the selector, refusing anything that is not a registered mode.

        ``setting`` is the deployment's own name for the selector, supplied by
        the caller that already composed it, so a refusal points at the variable
        the operator actually sets (``ACME_CONTACT_IDENTITY_SYSTEM``).
        """
        name = setting or "the identity-system selector"
        selected = (value or "").strip().lower()
        if not selected:
            raise ConfigurationError(
                f"{name} must name one identity system; "
                f"choose one of: {cls.allowed()}"
            )
        try:
            return cls(selected)
        except ValueError as exc:
            raise ConfigurationError(
                f"{name}={value!r} is not a registered identity "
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
    it (``…_CONTACT_IDENTITY_RESOURCE`` or ``<public url>/mcp``); ``local``
    derives it from ``…_CONTACT_PUBLIC_URL`` at assembly time, so ``None`` is
    the right value there.

    ``issuer`` is the authorization server for ``agentplane`` mode.  In
    ``local`` mode there is none: this service minted the token itself, so
    nothing is published to discover.
    """

    system: IdentitySystem = IdentitySystem.LOCAL
    issuer: str | None = None
    audience: str = DEFAULT_IDENTITY_AUDIENCE
    jwks_uri: str | None = None
    resource: str | None = None
    access_cookie: str = DEFAULT_IDENTITY_ACCESS_COOKIE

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
        # Error messages name the variable this deployment actually sets, so
        # they are composed from the same brand the reads are.
        names = EnvironmentNames.from_environment()
        if self.system is IdentitySystem.AGENTPLANE:
            if not (self.issuer or "").strip():
                raise ConfigurationError(
                    f"{names.branded('IDENTITY_OAUTH_ISSUER')} is required when "
                    f"{names.branded('IDENTITY_SYSTEM')}=agentplane"
                )
            if self.jwks_uri is not None and not self.jwks_uri.strip():
                raise ConfigurationError(
                    f"{names.branded('IDENTITY_OAUTH_JWKS_URI')} must not be "
                    "blank when set"
                )
            if not (self.audience or "").strip():
                raise ConfigurationError(
                    f"{names.branded('IDENTITY_OAUTH_AUDIENCE')} must not be "
                    "blank when set"
                )
            if not (self.resource or "").strip():
                raise ConfigurationError(
                    f"{names.branded('IDENTITY_RESOURCE')} (or "
                    f"{names.branded('PUBLIC_URL')}) is required when "
                    f"{names.branded('IDENTITY_SYSTEM')}=agentplane"
                )
            if not (self.access_cookie or "").strip():
                raise ConfigurationError(
                    f"{names.branded('IDENTITY_ACCESS_COOKIE')} must not be blank when set"
                )
            return
        if self.issuer is not None or self.jwks_uri is not None:
            raise ConfigurationError(
                f"{names.branded('IDENTITY_OAUTH_ISSUER')} (the OAUTH_* block) "
                "is only used by the agentplane identity system; "
                f"{names.branded('IDENTITY_SYSTEM')}=local checks its own token "
                "table instead — one deployment selects exactly one identity "
                "system"
            )
        if self.resource is not None:
            raise ConfigurationError(
                f"{names.branded('IDENTITY_RESOURCE')} is only used by the "
                "agentplane identity system; a local deployment's resource is "
                f"derived from {names.branded('PUBLIC_URL')}"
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

    def jwks_endpoint(self) -> str | None:
        """Where the issuer publishes its keys, or ``None`` in ``local`` mode."""
        if not self.is_console or not self.issuer:
            return None
        return self.jwks_uri or f"{self.issuer.rstrip('/')}{JWKS_PATH}"

    @classmethod
    def from_environment(cls) -> IdentityConfig:
        """Read the canonical identity block, honouring the selector."""
        names = EnvironmentNames.from_environment()
        selector = names.value("IDENTITY_SYSTEM")
        system = IdentitySystem.parse(
            selector if selector is not None else IdentitySystem.LOCAL.value,
            setting=names.branded("IDENTITY_SYSTEM"),
        )
        if system is IdentitySystem.LOCAL:
            supplied = [
                names.branded(field)
                for field in OAUTH_FIELDS
                if (names.value(field) or "").strip()
            ]
            if supplied:
                raise ConfigurationError(
                    f"{names.branded('IDENTITY_SYSTEM')}=local cannot be combined "
                    f"with {', '.join(supplied)}; one deployment selects exactly "
                    f"one identity system"
                )
            return cls(system=system, resource=None)

        # Read the server block only for the mode that needs a resource URL: a
        # standalone deployment's identity must not depend on bind settings.
        server = get_server_config()
        issuer = (names.value("IDENTITY_OAUTH_ISSUER") or "").strip()
        audience = (names.value("IDENTITY_OAUTH_AUDIENCE") or "").strip()
        jwks_uri = (names.value("IDENTITY_OAUTH_JWKS_URI") or "").strip()
        resource = (names.value("IDENTITY_RESOURCE") or "").strip()
        access_cookie = (
            names.value("IDENTITY_ACCESS_COOKIE") or ""
        ).strip() or DEFAULT_IDENTITY_ACCESS_COOKIE
        return cls(
            system=system,
            issuer=issuer,
            audience=audience or DEFAULT_IDENTITY_AUDIENCE,
            jwks_uri=jwks_uri or None,
            resource=resource or cls.mcp_resource_for(server),
            access_cookie=access_cookie,
        )

    @classmethod
    def mcp_resource_for(cls, server: ServerConfig) -> str:
        """``<public url>/mcp``: the default resource identifier."""
        return f"{server.public_url.rstrip('/')}/mcp"


def get_identity_config() -> IdentityConfig:
    """Read the identity block once per process."""
    return IdentityConfig.from_environment()


# ── Standalone sign-in ───────────────────────────────────────────────────────
#
# Only a ``local`` deployment serves a browser sign-in; a console deployment
# authenticates people at the shared issuer and never reads this block.  Every
# value is deployment-owned, so it is read here (the one settings module) and
# handed to ``standalone.StandaloneIdentity`` as a frozen value object.

#: The fields of the standalone sign-in block.
WEB_FIELDS = (
    "WEB_SESSION_COOKIE",
    "WEB_SESSION_SECRET",
    "WEB_SESSION_TTL",
    "WEB_SESSION_SECURE",
    "WEB_SESSION_SAMESITE",
    "WEB_CSRF_COOKIE",
    "WEB_CSRF_FIELD",
    "WEB_LOCALE_COOKIE",
)

#: Twelve hours: a working day in front of one address book.  The signed cookie
#: carries the same window, and every verification re-reads the account row.
DEFAULT_SESSION_TTL_SECONDS = 12 * 60 * 60

#: ``lax`` rather than ``strict``: the sign-in form is reached by a redirect from
#: a link, and ``strict`` would withhold the cookie on that first navigation.
DEFAULT_SESSION_SAMESITE = "lax"


@dataclass(frozen=True)
class WebConfig:
    """The standalone sign-in surface's deployment values.

    Host-only by construction: there is no ``domain`` field, because each
    application serves this surface on its own origin and a ``Domain=`` cookie
    is exactly the shared-container shape this design rejects.

    ``session_secret`` is the one value with no default.  It signs the session
    cookie, so a deployment that has not set it cannot serve a sign-in at all —
    failing at startup is better than accepting a cookie signed by a secret
    nobody chose.
    """

    session_cookie: str
    session_secret: str
    session_ttl: int
    session_secure: bool
    session_samesite: str
    csrf_cookie: str
    csrf_field: str
    locale_cookie: str


def get_web_config() -> WebConfig:
    """Read the standalone sign-in block (``local`` mode only)."""
    names = EnvironmentNames.from_environment()
    secret = (names.value("WEB_SESSION_SECRET") or "").strip()
    if not secret:
        raise ConfigurationError(
            f"{names.branded('WEB_SESSION_SECRET')} is required: a local deployment "
            "signs its session cookie with it"
        )
    try:
        ttl = int(names.read("WEB_SESSION_TTL", str(DEFAULT_SESSION_TTL_SECONDS)))
    except ValueError as exc:
        raise ConfigurationError(
            f"{names.branded('WEB_SESSION_TTL')} must be an integer number of seconds"
        ) from exc
    if ttl <= 0:
        raise ConfigurationError(
            f"{names.branded('WEB_SESSION_TTL')} must be positive"
        )
    secure_raw = (names.value("WEB_SESSION_SECURE") or "").strip().lower()
    if secure_raw:
        secure = secure_raw in ("1", "true", "yes", "on")
    else:
        # A cookie may only travel over TLS unless the deployment is a loopback
        # development install; deriving it from the published URL keeps the
        # two from disagreeing.
        secure = get_server_config().scheme != "http"
    samesite = (names.value("WEB_SESSION_SAMESITE") or DEFAULT_SESSION_SAMESITE).strip().lower()
    return WebConfig(
        session_cookie=names.read("WEB_SESSION_COOKIE", "contact_session"),
        session_secret=secret,
        session_ttl=ttl,
        session_secure=secure,
        session_samesite=samesite,
        csrf_cookie=names.read("WEB_CSRF_COOKIE", "contact_csrf"),
        csrf_field=names.read("WEB_CSRF_FIELD", "csrf_token"),
        locale_cookie=names.read("WEB_LOCALE_COOKIE", "contact_locale"),
    )
