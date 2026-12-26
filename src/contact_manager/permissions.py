# src/contact_manager/permissions.py
"""The human-readable half of the permission declaration.

The scope vocabulary lives in :mod:`contact_manager.scopes`, the tool map in
:mod:`contact_manager.auth`, and the translated labels in
:mod:`contact_manager.manifest`.  This module adds only the sentences behind
each scope -- what holding it lets a caller do, who should normally hold it,
and how much damage a mistake can do -- and derives the enforcement column by
inverting ``MCP_TOOL_SCOPES``.  There is no second scope list: a scope added to
``SCOPES`` without a row here fails the guard test rather than silently
disappearing from the page.

``NO_SCOPE`` is declared alongside the grantable scopes because ``whoami`` is
mapped to it in ``MCP_TOOL_SCOPES``.  It is not a grant: the machine-readable
manifest still publishes exactly ``SCOPES``.
"""

from __future__ import annotations

import gettext
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from rhosocial.agentplane.security.scopes import NO_SCOPE

from .auth import MCP_TOOL_SCOPES
from .config import IdentityConfig, ServerConfig
from .manifest import AgentAppManifest
from .scopes import APP_ID, READ, SCOPES, WRITE

PERMISSIONS_PATH = "/admin/permissions"
#: ``NO_SCOPE`` is the empty string in agentplane's gate; people need a visible
#: token for the row, not a blank <code> cell.
NO_SCOPE_DISPLAY = "NO_SCOPE"

LANGUAGES = ("en", "zh_CN", "ar", "fr", "ru", "es")
DEFAULT_LOCALE = "en"
RTL_LOCALES = frozenset({"ar"})
LOCALES_DIR = Path(__file__).resolve().parent / "locales"

Holder = Literal["anonymous", "user", "operator", "agent"]
Risk = Literal["low", "medium", "high"]

#: Every scope the declaration page must explain: the grantable vocabulary plus
#: the sentinel ``whoami`` is mapped to.
DECLARABLE_SCOPES: frozenset[str] = frozenset(SCOPES) | {NO_SCOPE}

#: Translated label for ``NO_SCOPE``.  Grantable scopes take their labels from
#: ``AgentAppManifest.PERMISSION_LABELS``; there is no second label table for them.
NO_SCOPE_LABELS: dict[str, str] = {
    "en": "No permission required",
    "zh_CN": "无需权限",
    "ar": "لا تتطلب إذنًا",
    "fr": "Aucune autorisation requise",
    "ru": "Разрешение не требуется",
    "es": "No se requiere permiso",
}

#: The English source sentences are msgids in the six language catalogues.
ALLOWS_READ = "Read the caller's own contacts and export them as vCard 4.0."
ALLOWS_WRITE = (
    "Create, update, soft-delete and import the caller's own contacts and their "
    "contact points."
)
ALLOWS_NO_SCOPE = "Report the caller's own identity and granted scopes."


class PermissionDeclaration(BaseModel):
    """One declared permission: the sentence behind a scope name."""

    model_config = ConfigDict(frozen=True)

    scope: str
    allows: str = Field(min_length=1)
    suggested_holder: Holder
    risk: Risk
    labels: dict[str, str]
    enforced_on: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_coverage(self) -> PermissionDeclaration:
        if self.scope not in DECLARABLE_SCOPES:
            raise ValueError(f"declaration for an undeclared scope: {self.scope!r}")
        missing = set(LANGUAGES) - set(self.labels)
        if missing:
            raise ValueError(
                f"scope {self.scope!r} has no label for: {', '.join(sorted(missing))}"
            )
        if not self.enforced_on:
            raise ValueError(f"scope {self.scope!r} gates no tool")
        return self


class ApplicationInfo(BaseModel):
    """Who this application is, as published in its manifest."""

    model_config = ConfigDict(frozen=True)

    id: str
    purpose: str
    base_url: str
    scope_count: int


class RelatedSystem(BaseModel):
    """One dependency described by this deployment's configuration."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    value: str = Field(min_length=1)


class DeploymentApp(BaseModel):
    """An application projected from a deployment-provided registry."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    purpose: str = Field(min_length=1)


class DeclarationPage(BaseModel):
    """The typed view model of the human-readable declaration page."""

    model_config = ConfigDict(frozen=True)

    application: ApplicationInfo
    declarations: tuple[PermissionDeclaration, ...]
    related: tuple[RelatedSystem, ...]
    other_apps: tuple[DeploymentApp, ...] | None = None


class PermissionRow(BaseModel):
    """One translated table row projected from :class:`PermissionDeclaration`."""

    model_config = ConfigDict(frozen=True)

    scope: str
    label: str
    allows: str
    suggested_holder: str
    risk: str
    enforced_on: tuple[str, ...]


class LocalePolicy:
    """Explicit six-language negotiation, matching the shipped sign-in surface."""

    NEAR_LOCALES: ClassVar[dict[str, str]] = {
        "pt": "es",
        "gl": "es",
        "ca": "es",
        "uk": "ru",
        "be": "ru",
        "fa": "ar",
        "ur": "ar",
    }

    @classmethod
    def match(cls, tag: str | None) -> str | None:
        """One of the six catalogue spellings, or ``None``."""
        if not tag:
            return None
        cleaned = tag.strip().replace("_", "-")
        if not cleaned:
            return None
        primary = cleaned.split("-", 1)[0].lower()
        if primary == "zh":
            return "zh_CN"
        if primary in LANGUAGES:
            return primary
        return cls.NEAR_LOCALES.get(primary)

    @classmethod
    def direction(cls, locale: str) -> str:
        """``rtl`` for Arabic, ``ltr`` otherwise."""
        return "rtl" if cls.match(locale) in RTL_LOCALES else "ltr"

    @classmethod
    def negotiate(cls, cookie: str | None, accept_language: str | None) -> str:
        """Explicit choice first, then the browser's preference list, then English."""
        chosen = cls.match(cookie)
        if chosen is not None:
            return chosen
        candidates: list[tuple[float, int, str]] = []
        for index, raw in enumerate((accept_language or "").split(",")):
            tag, _, params = raw.strip().partition(";")
            matched = cls.match(tag)
            if matched is None:
                continue
            quality = 1.0
            for parameter in params.split(";"):
                key, sep, value = parameter.strip().partition("=")
                if sep and key.lower() == "q":
                    try:
                        quality = float(value)
                    except ValueError:
                        quality = 0.0
            if quality > 0:
                candidates.append((quality, index, matched))
        if candidates:
            candidates.sort(key=lambda item: (-item[0], item[1]))
            return candidates[0][2]
        return DEFAULT_LOCALE


class PermissionCatalogue:
    """Loads the six shipped ``.po`` catalogues for one process."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = Path(directory) if directory is not None else LOCALES_DIR
        self._cache: dict[str, gettext.NullTranslations] = {}

    def translations(self, locale: str) -> gettext.NullTranslations:
        """The catalogue for *locale*, falling back to the English source strings."""
        matched = LocalePolicy.match(locale) or DEFAULT_LOCALE
        cached = self._cache.get(matched)
        if cached is not None:
            return cached
        result = self._load(matched)
        self._cache[matched] = result
        return result

    def _load(self, locale: str) -> gettext.NullTranslations:
        if locale == DEFAULT_LOCALE:
            return gettext.NullTranslations()
        source = self._directory / locale / "LC_MESSAGES" / "messages.po"
        if not source.is_file():
            return gettext.NullTranslations()
        try:
            from babel.messages.mofile import write_mo
            from babel.messages.pofile import read_po
        except ImportError:
            return gettext.NullTranslations()
        with source.open("rb") as stream:
            catalog = read_po(stream)
        buffer = BytesIO()
        write_mo(buffer, catalog)
        buffer.seek(0)
        return gettext.GNUTranslations(buffer)


class DeclarationCatalogue:
    """Builds the declaration from the same tables the MCP gate enforces."""

    PURPOSE = (
        "Multi-user address book over MCP (Streamable HTTP) and CLI, scoped to "
        "the authenticated caller."
    )
    #: ``scope -> (allows, suggested_holder, risk)``.  ``enforced_on`` and
    #: ``labels`` are always derived, never copied by hand.
    _SENTENCES: ClassVar[dict[str, tuple[str, Holder, Risk]]] = {
        READ: (ALLOWS_READ, "user", "low"),
        WRITE: (ALLOWS_WRITE, "user", "medium"),
        NO_SCOPE: (ALLOWS_NO_SCOPE, "anonymous", "low"),
    }

    def __init__(
        self,
        *,
        server: ServerConfig,
        identity: IdentityConfig,
        manifest: AgentAppManifest,
        registry: Sequence[DeploymentApp] = (),
    ) -> None:
        self._server = server
        self._identity = identity
        self._manifest = manifest
        self._registry = tuple(registry)

    def declarations(self) -> tuple[PermissionDeclaration, ...]:
        """One declaration per scope, in vocabulary order, then ``NO_SCOPE``."""
        order = tuple(SCOPES) + (NO_SCOPE,)
        return tuple(
            PermissionDeclaration(
                scope=scope,
                allows=self._SENTENCES[scope][0],
                suggested_holder=self._SENTENCES[scope][1],
                risk=self._SENTENCES[scope][2],
                labels=self._labels(scope),
                enforced_on=self._enforced_on(scope),
            )
            for scope in order
        )

    def page_data(self) -> DeclarationPage:
        """The complete static view model; performs no I/O and no lookup."""
        return DeclarationPage(
            application=ApplicationInfo(
                id=APP_ID,
                purpose=self.PURPOSE,
                base_url=self._server.public_url.rstrip("/"),
                scope_count=len(SCOPES),
            ),
            declarations=self.declarations(),
            related=self._related_systems(),
            other_apps=self._registry or None,
        )

    def rows(self, catalogue: PermissionCatalogue, locale: str) -> tuple[PermissionRow, ...]:
        """Translate one declaration row per scope, without changing its facts."""
        translations = catalogue.translations(locale)
        return tuple(
            PermissionRow(
                scope=item.scope or NO_SCOPE_DISPLAY,
                label=item.labels.get(LocalePolicy.match(locale) or DEFAULT_LOCALE)
                or item.labels[DEFAULT_LOCALE],
                allows=translations.gettext(item.allows),
                suggested_holder=translations.gettext(item.suggested_holder),
                risk=translations.gettext(item.risk),
                enforced_on=item.enforced_on,
            )
            for item in self.declarations()
        )

    def _labels(self, scope: str) -> dict[str, str]:
        if scope == NO_SCOPE:
            return dict(NO_SCOPE_LABELS)
        labels = self._manifest.permission_label(scope)
        return {tag: labels.get(tag, scope) for tag in LANGUAGES}

    @staticmethod
    def _enforced_on(scope: str) -> tuple[str, ...]:
        return tuple(tool for tool, gate in MCP_TOOL_SCOPES.items() if gate == scope)

    def _related_systems(self) -> tuple[RelatedSystem, ...]:
        """Only coordinates that actually exist in this deployment's config."""
        systems = [RelatedSystem(name="Identity system", value=self._identity.system.value)]
        if self._identity.is_console:
            systems.append(RelatedSystem(name="Issuer", value=str(self._identity.issuer)))
            systems.append(RelatedSystem(name="Audience", value=self._identity.audience))
            endpoint = self._identity.jwks_endpoint()
            if endpoint:
                systems.append(RelatedSystem(name="JWKS", value=endpoint))
        else:
            base = self._server.public_url.rstrip("/")
            systems.append(RelatedSystem(name="Sign-in", value=f"{base}/auth/login"))
        return tuple(systems)


__all__ = [
    "ALLOWS_NO_SCOPE",
    "ALLOWS_READ",
    "ALLOWS_WRITE",
    "DECLARABLE_SCOPES",
    "DEFAULT_LOCALE",
    "LANGUAGES",
    "LOCALES_DIR",
    "NO_SCOPE_DISPLAY",
    "NO_SCOPE_LABELS",
    "PERMISSIONS_PATH",
    "RTL_LOCALES",
    "ApplicationInfo",
    "DeclarationCatalogue",
    "DeclarationPage",
    "DeploymentApp",
    "LocalePolicy",
    "PermissionCatalogue",
    "PermissionDeclaration",
    "PermissionRow",
    "RelatedSystem",
]
