# src/contact_manager/manifest.py
"""The document this service publishes at ``/.well-known/agent-app.json``.

The management plane (``agentplane-console``) reads it to answer three
questions: what this application is, which permissions it can judge, and which
cards it offers the dashboard.  Nothing here is a secret -- the document is
unauthenticated by design and names permissions, never credentials.

The shape mirrors the platform's ``AppManifest`` contract field for field, but
the models are local: projects in this family never import each other's
internals, and this service does not depend on ``rhosocial-agentplane`` at
runtime.  Validation lives in the models (Pydantic), per the organisation's
typed-I/O rule; :class:`AgentAppManifest` only decides the values.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import __version__
from .config import IdentityConfig, ServerConfig
from .scopes import APP_ID, READ, SCOPES, WRITE

#: ``app_id`` is the permission namespace prefix, so it may not contain the
#: ``.`` that separates ``<app_id>.<resource>``.
APP_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
LANGUAGE_PATTERN = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
URL_PATTERN = re.compile(r"^https?://\S+$")
#: Three numeric segments are the floor; PEP 440 and semver suffixes both pass.
VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:[.\-+].*)?$")

SCHEMA_VERSION = 1

#: Widget kinds the dashboard can render today.  ``embed`` is a valid
#: declaration but is reserved, so it is kept and skipped like any unknown kind.
SUPPORTED_WIDGET_KINDS = frozenset({"summary", "link"})


class OwnerDescriptor(BaseModel):
    """Who runs the application, for the operator reading the catalogue."""

    model_config = ConfigDict(frozen=True)

    name: str = ""
    contact: str = ""


class PermissionDescriptor(BaseModel):
    """One permission the application can judge, with its translated label."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    label: dict[str, str] = Field(default_factory=dict)


class WidgetDescriptor(BaseModel):
    """One card the application offers the dashboard.

    The application owns the content; the console owns the layout.  A
    ``summary`` returns data, a ``link`` navigates, and ``embed`` is reserved
    for the sandboxed iframe contract.
    """

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    title: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    required_permission: str | None = None
    size: str = "normal"
    refresh_seconds: int | None = None

    @property
    def supported(self) -> bool:
        """Whether the dashboard can render this kind today."""
        return self.kind in SUPPORTED_WIDGET_KINDS

    @model_validator(mode="after")
    def _needs_a_url(self) -> WidgetDescriptor:
        # An unknown kind is a newer platform's widget: keep it, but a widget
        # the dashboard would have to fetch still has to say where.
        if self.kind != "summary" and not URL_PATTERN.match(self.url):
            raise ValueError(f"widget {self.id!r} needs an http(s) url")
        return self


class FeedDescriptor(BaseModel):
    """One recurring digest the application can hand the console."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    title: dict[str, str] = Field(default_factory=dict)
    url: str
    required_permission: str | None = None

    @model_validator(mode="after")
    def _needs_a_url(self) -> FeedDescriptor:
        if not URL_PATTERN.match(self.url):
            raise ValueError(f"feed {self.id!r} needs an http(s) url")
        return self


class AppManifest(BaseModel):
    """The whole document, validated against the platform contract.

    ``extra="forbid"`` is deliberate even though readers ignore unknown fields:
    this model is what *this* service writes, and a typo in a field name would
    otherwise silently disappear from the published document.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = SCHEMA_VERSION
    app_id: str
    name: str = Field(min_length=1)
    version: str
    source: str = ""
    license: str = ""
    owner: OwnerDescriptor = Field(default_factory=OwnerDescriptor)
    build: dict[str, str] = Field(default_factory=dict)
    languages: tuple[str, ...]
    default_language: str
    entry_points: dict[str, str] = Field(default_factory=dict)
    health: dict[str, str] = Field(default_factory=dict)
    identity: dict[str, Any] = Field(default_factory=dict)
    permissions: tuple[PermissionDescriptor, ...] = ()
    widgets: tuple[WidgetDescriptor, ...] = ()
    feeds: tuple[FeedDescriptor, ...] = ()
    capabilities: dict[str, Any] = Field(default_factory=dict)

    @field_validator("schema_version")
    @classmethod
    def _schema_version_is_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("schema_version must be at least 1")
        return value

    @field_validator("app_id")
    @classmethod
    def _app_id_is_a_namespace(cls, value: str) -> str:
        if not APP_ID_PATTERN.match(value):
            raise ValueError(f"not an app id: {value!r}")
        return value

    @field_validator("version")
    @classmethod
    def _version_has_three_segments(cls, value: str) -> str:
        # A leading ``v`` is what the console strips anyway; normalising it here
        # keeps the published document in the one spelling the contract names.
        text = value.strip().lstrip("vV")
        if not VERSION_PATTERN.match(text):
            raise ValueError(f"not a version: {value!r}")
        return text

    @field_validator("languages")
    @classmethod
    def _languages_are_tags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("languages must be non-empty")
        # ``zh_CN`` is the catalogue spelling this project ships; BCP 47 spells
        # it ``zh-CN``, so the underscore is normalised rather than refused.
        tags = tuple(item.replace("_", "-") for item in value)
        for tag in tags:
            if not LANGUAGE_PATTERN.match(tag):
                raise ValueError(f"not a language tag: {tag!r}")
        return tags

    @field_validator("default_language")
    @classmethod
    def _default_language_is_a_tag(cls, value: str) -> str:
        return value.replace("_", "-")

    @field_validator("entry_points", "health")
    @classmethod
    def _url_maps(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not URL_PATTERN.match(item):
                raise ValueError(f"{key!r} is not an http(s) url: {item!r}")
        return value

    @model_validator(mode="after")
    def _cross_field_rules(self) -> AppManifest:
        if self.default_language not in self.languages:
            raise ValueError("default_language must be one of the declared languages")
        for permission in self.permissions:
            if not permission.name.startswith(f"{self.app_id}."):
                raise ValueError(
                    f"permission {permission.name!r} is outside the app id {self.app_id!r}"
                )
        return self

    def document(self) -> dict[str, Any]:
        """The JSON-serialisable document, without empty optional sections.

        ``owner`` and ``build`` are structured fields with defaults, so a
        manifest that has nothing to say about them would otherwise publish
        ``{"name": "", "contact": ""}`` -- noise the console has to ignore.
        """
        data = self.model_dump(mode="json", exclude_none=True)
        if not (self.owner.name or self.owner.contact):
            data.pop("owner", None)
        if not self.build:
            data.pop("build", None)
        return data


class AgentAppManifest:
    """Build this service's :class:`AppManifest` from the process settings.

    One instance per ASGI application, not per request: the document changes
    only when the process's settings do.
    """

    NAME = "Contact Manager"
    #: Where the document is published.  The ASGI wrapper answers it without a
    #: token: the management plane holds no user credential.
    PATH = "/.well-known/agent-app.json"
    SOURCE = "https://github.com/rhosocial/python-contact-manager"
    LICENSE = "Apache-2.0"
    #: The six UN working languages.  ``en`` is the source language.
    LANGUAGES = ("en", "zh-CN", "ar", "fr", "ru", "es")
    DEFAULT_LANGUAGE = "en"
    CAPABILITIES: ClassVar[dict[str, bool]] = {"directory_snapshot": False}

    #: Labels are catalogue spellings (``zh_CN``), while ``languages`` above is
    #: BCP 47 (``zh-CN``) -- the same split the platform's own example uses.
    PERMISSION_LABELS: ClassVar[dict[str, dict[str, str]]] = {
        READ: {
            "en": "Read contacts",
            "zh_CN": "读取联系人",
            "ar": "قراءة جهات الاتصال",
            "fr": "Lire les contacts",
            "ru": "Чтение контактов",
            "es": "Leer contactos",
        },
        WRITE: {
            "en": "Manage contacts",
            "zh_CN": "管理联系人",
            "ar": "إدارة جهات الاتصال",
            "fr": "Gérer les contacts",
            "ru": "Управление контактами",
            "es": "Gestionar contactos",
        },
    }

    def __init__(
        self, server: ServerConfig, identity: IdentityConfig | None = None
    ) -> None:
        self._server = server
        # ``None`` means the standalone answer — this service checks its own
        # tokens — so the document stays constructible from a ServerConfig
        # alone (tests, tooling).  The server always passes the selected
        # identity config, because a console deployment must not publish a
        # binding its tokens do not have.
        self._identity = identity or IdentityConfig()

    def base_url(self) -> str:
        return self._server.public_url.rstrip("/")

    def entry_points(self) -> dict[str, str]:
        """The ends this deployment has: MCP over Streamable HTTP only.

        No ``web`` or ``rest`` entry is invented -- a URL the deployment does
        not answer would send the console somewhere that 404s.
        """
        return {"mcp": self._server.mcp_path}

    def health(self) -> dict[str, str]:
        base = self.base_url()
        return {"live": f"{base}/livez", "ready": f"{base}/readyz"}

    def identity(self) -> dict[str, Any]:
        """How a caller is bound to this application.

        ``token_claims`` is the console binding: the shared authorization
        server signs a JWT, and ``audience`` plus ``scopes`` are what the
        management plane needs to map a person onto this app's permissions.
        ``opaque_token`` is the standalone binding: a bearer token is opaque and
        resolves only against this service's own token table, so there is no
        issuer or audience for the platform to describe.
        """
        if self._identity.is_console:
            return {
                "binding": "token_claims",
                "audience": self._identity.audience,
                "scopes": list(SCOPES),
            }
        return {"binding": "opaque_token", "scopes": list(SCOPES)}

    def permission_label(self, scope: str) -> dict[str, str]:
        """The translated label of one scope; the scope name if none was written."""
        return dict(self.PERMISSION_LABELS.get(scope, {"en": scope}))

    def permissions(self) -> tuple[PermissionDescriptor, ...]:
        """Every permission a person may hold, in the vocabulary's own order."""
        return tuple(
            PermissionDescriptor(name=scope, label=self.permission_label(scope)) for scope in SCOPES
        )

    def widgets(self) -> tuple[WidgetDescriptor, ...]:
        """No card: there is no web end for a link to point at."""
        return ()

    def feeds(self) -> tuple[FeedDescriptor, ...]:
        """No feed: the console pulls the manifest, nothing is pushed."""
        return ()

    def build(self) -> AppManifest:
        return AppManifest(
            app_id=APP_ID,
            name=self.NAME,
            version=__version__,
            source=self.SOURCE,
            license=self.LICENSE,
            languages=self.LANGUAGES,
            default_language=self.DEFAULT_LANGUAGE,
            entry_points=self.entry_points(),
            health=self.health(),
            identity=self.identity(),
            permissions=self.permissions(),
            widgets=self.widgets(),
            feeds=self.feeds(),
            capabilities=dict(self.CAPABILITIES),
        )
