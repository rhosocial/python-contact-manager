"""The human-readable permission declaration, its guards and its route.

No database and no HTTP server: the declaration is checked against the tables
the MCP gate enforces, the template is rendered statically in all six UN
languages, and both identity modes' routes are driven in-process over ASGI.
"""

from __future__ import annotations

import pytest
from rhosocial.agentplane.security import Principal
from rhosocial.agentplane.security.scopes import NO_SCOPE

from contact_manager.auth import MCP_TOOL_SCOPES, TOOL_SCOPES
from contact_manager.config import IdentityConfig, IdentitySystem, ServerConfig
from contact_manager.manifest import AgentAppManifest
from contact_manager.mcp_server import PRM_PATH, _Assembly
from contact_manager.permissions import (
    DECLARABLE_SCOPES,
    DEFAULT_LOCALE,
    LANGUAGES,
    NO_SCOPE_DISPLAY,
    PERMISSIONS_PATH,
    DeclarationCatalogue,
    DeploymentApp,
    LocalePolicy,
    PermissionCatalogue,
)
from contact_manager.permissions_web import STATIC_DIR, TEMPLATES_DIR
from contact_manager.scopes import SCOPES

LOCAL = IdentityConfig(system=IdentitySystem.LOCAL)
LOCAL_SERVER = ServerConfig(public_url="http://127.0.0.1:8000")
CONSOLE = IdentityConfig(
    system=IdentitySystem.AGENTPLANE,
    issuer="https://id.example.com/realms/rhosocial",
    audience="contact",
    resource="https://contact.example.com/mcp",
)
CONSOLE_SERVER = ServerConfig(public_url="https://contact.example.com")


def _catalogue(
    identity: IdentityConfig = LOCAL,
    server: ServerConfig = LOCAL_SERVER,
    registry=(),
):
    manifest = AgentAppManifest(server, identity)
    return DeclarationCatalogue(
        server=server, identity=identity, manifest=manifest, registry=registry
    )


def _surface(identity: IdentityConfig = LOCAL, server: ServerConfig = LOCAL_SERVER, **kwargs):
    from contact_manager.permissions_web import PermissionsWebSurface

    catalogue = _catalogue(identity, server)
    async def _deny(_request):
        return False

    return PermissionsWebSurface(
        catalogue=catalogue,
        translations=PermissionCatalogue(),
        locale_cookie="contact_locale",
        locale_secure=False,
        locale_samesite="lax",
        authenticate=_deny,
        sign_in_url="",
        **kwargs,
    )


# ── Guards: the page and the gate share one vocabulary ───────────────────────


def test_every_scope_has_exactly_one_declaration():
    items = _catalogue().declarations()
    declared = [item.scope for item in items]
    assert len(declared) == len(set(declared))
    assert set(declared) == DECLARABLE_SCOPES
    assert set(SCOPES) <= set(declared)
    assert NO_SCOPE in declared


def test_every_tool_maps_to_a_declared_scope_and_nothing_is_an_orphan():
    items = _catalogue().declarations()
    declared = {item.scope: item for item in items}
    assert set(TOOL_SCOPES.values()) <= set(SCOPES)
    assert set(MCP_TOOL_SCOPES.values()) <= set(declared)
    for scope, item in declared.items():
        expected = tuple(tool for tool, gate in MCP_TOOL_SCOPES.items() if gate == scope)
        assert item.enforced_on == expected, scope
        assert item.enforced_on, f"{scope} gates no tool"
    assert {item.scope for item in items} == set(MCP_TOOL_SCOPES.values())


def test_every_scope_has_a_label_in_all_six_languages():
    for item in _catalogue().declarations():
        assert set(item.labels) == set(LANGUAGES)
        for tag in LANGUAGES:
            assert item.labels[tag].strip(), (item.scope, tag)


def test_the_manifest_still_publishes_only_grantable_scopes():
    manifest = AgentAppManifest(LOCAL_SERVER, LOCAL).build()
    assert tuple(permission.name for permission in manifest.permissions) == SCOPES


def test_declaration_rejects_unknown_scope_missing_label_or_empty_enforcement():
    from pydantic import ValidationError

    from contact_manager.permissions import PermissionDeclaration

    base = {
        "scope": SCOPES[0],
        "allows": "Read contacts.",
        "suggested_holder": "user",
        "risk": "low",
        "labels": {tag: SCOPES[0] for tag in LANGUAGES},
        "enforced_on": ("get_contact",),
    }
    with pytest.raises(ValidationError):
        PermissionDeclaration(**{**base, "scope": "other.contacts:read"})
    with pytest.raises(ValidationError):
        PermissionDeclaration(**{**base, "labels": {"en": "Read"}})
    with pytest.raises(ValidationError):
        PermissionDeclaration(**{**base, "enforced_on": ()})


def test_locale_negotiation_covers_six_languages_and_normalisation():
    assert LocalePolicy.match("zh-TW") == "zh_CN"
    assert LocalePolicy.match("pt-BR") == "es"
    assert LocalePolicy.match("uk-UA") == "ru"
    assert LocalePolicy.match("de-DE") is None
    assert LocalePolicy.negotiate("ar", "fr") == "ar"
    assert LocalePolicy.negotiate(None, "zh-TW;q=0.9,en;q=0.5") == "zh_CN"
    assert LocalePolicy.negotiate(None, "de-DE") == DEFAULT_LOCALE
    assert LocalePolicy.direction("ar") == "rtl"
    assert LocalePolicy.direction("en") == "ltr"


# ── Static render: real template, real stylesheet, no server ─────────────────


@pytest.mark.parametrize(
    ("locale", "marker"),
    (
        ("en", "Not enumerated by this application"),
        ("zh_CN", "本应用不枚举部署中的应用"),
        ("ar", "لا يُعدد هذا التطبيق تطبيقات النشر"),
        ("fr", "Non énumérée par cette application"),
        ("ru", "Не перечисляются этим приложением"),
        ("es", "No enumeradas por esta aplicación"),
    ),
)
def test_the_page_renders_in_all_six_languages(locale, marker):
    page = _surface().render_page(locale)
    assert marker in page
    for scope in SCOPES:
        assert scope in page
    assert NO_SCOPE_DISPLAY in page
    assert "get_contact" in page
    assert "import_vcard" in page
    assert "whoami" in page
    assert 'href="/static/permissions/permissions.css"' in page
    assert "session_secret" not in page
    assert (STATIC_DIR / "permissions.css").is_file()
    assert (TEMPLATES_DIR / "permissions.html").is_file()
    if locale == "ar":
        assert 'dir="rtl"' in page
    else:
        assert 'dir="ltr"' in page


def test_the_page_uses_logical_properties_only_for_layout():
    css = (STATIC_DIR / "permissions.css").read_text(encoding="utf-8")
    assert "margin-block-end" in css
    assert "margin-left" not in css and "margin-right" not in css
    assert "padding-left" not in css and "padding-right" not in css
    tokens = (TEMPLATES_DIR / "permissions.html").read_text(encoding="utf-8")
    assert "--radius-card" not in tokens


def test_related_systems_come_from_config_and_registry_is_read_only():
    local = _surface().render_page("en")
    assert "http://127.0.0.1:8000/auth/login" in local
    assert "Issuer" not in local

    console = _surface(CONSOLE, CONSOLE_SERVER).render_page("en")
    assert CONSOLE.issuer in console
    assert CONSOLE.audience in console
    assert CONSOLE.jwks_endpoint() in console
    assert "/auth/login" not in console

    registry = (
        DeploymentApp(name="Other App", purpose="A read-only projection."),
    )
    rendered = _surface().render_page("en") if False else None
    from contact_manager.permissions_web import PermissionsWebSurface

    surface = PermissionsWebSurface(
        catalogue=_catalogue(registry=registry),
        translations=PermissionCatalogue(),
        locale_cookie="contact_locale",
        locale_secure=False,
        locale_samesite="lax",
        authenticate=_surface()._authenticate,
        sign_in_url="",
    )
    rendered = surface.render_page("en")
    assert "Other App" in rendered
    assert "A read-only projection." in rendered
    assert "Not enumerated by this application" not in rendered


def test_unauthenticated_render_never_shows_the_scope_table():
    page = _surface().render_page("en", signed_in=False)
    assert "Sign-in required" in page
    assert "href=\"/auth/login\"" not in page
    assert "contact.contacts:read" not in page


# ── Route behaviour: local and console ──────────────────────────────────────


async def _create_account(username: str, password: str):
    from rhosocial.user.models.identity.password import set_password_async
    from rhosocial.user.models.identity.profile import create_user_async

    user = await create_user_async(username, f"{username}@example.test")
    await set_password_async(user, password)
    return user


async def _login(client, username: str, password: str):
    from contact_manager.config import get_web_config

    web = get_web_config()
    page = await client.get("/auth/login")
    assert page.status_code == 200
    csrf = client.cookies.get(web.csrf_cookie) or page.cookies.get(web.csrf_cookie)
    assert csrf
    return await client.post(
        "/auth/login",
        data={
            "username": username,
            "password": password,
            "next": "/",
            web.csrf_field: csrf,
        },
        follow_redirects=False,
    )


@pytest.fixture
def local_app(offline_identity, run_app, monkeypatch):
    """The real process app with its pool replaced by the offline one."""
    from contextlib import asynccontextmanager

    import httpx

    import contact_manager.mcp_server as server_module
    from contact_manager.mcp_server import build_asgi_app

    async def _offline_pool():
        return offline_identity

    monkeypatch.setattr(server_module, "create_pool", _offline_pool)
    saved = server_module.STATE.pool
    app = build_asgi_app()

    @asynccontextmanager
    async def _client():
        async with run_app(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=LOCAL_SERVER.public_url
            ) as client:
                yield client

    try:
        yield _client
    finally:
        server_module.STATE.pool = saved


async def test_local_route_requires_a_signed_in_browser(local_app):
    await _create_account("alice", "correct horse")
    async with local_app() as client:
        anonymous = await client.get(PERMISSIONS_PATH)
        assert anonymous.status_code == 401
        assert "Sign-in required" in anonymous.text
        assert "contact.contacts:read" not in anonymous.text

        assert (await _login(client, "alice", "correct horse")).status_code == 303
        page = await client.get(PERMISSIONS_PATH)
        assert page.status_code == 200
        assert "contact.contacts:read" in page.text
        assert "contact.contacts:write" in page.text
        assert "import_vcard" in page.text
        assert "whoami" in page.text
        assert "Not enumerated by this application" in page.text
        assert "http://127.0.0.1:8000/auth/login" in page.text
        assert "offline-test-session-secret" not in page.text

        arabic = await client.get(PERMISSIONS_PATH, headers={"accept-language": "ar"})
        assert 'dir="rtl"' in arabic.text
        assert "الأذونات" in arabic.text


async def test_locale_switch_remembered_by_the_permissions_surface():
    import httpx

    app = _surface().app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=CONSOLE_SERVER.public_url) as client:
        refused = await client.get("/locale", params={"lang": "de"})
        assert refused.status_code == 404
        response = await client.get(
            "/locale", params={"lang": "zh-TW", "next": PERMISSIONS_PATH}
        )
        assert response.status_code == 303
        assert client.cookies.get("contact_locale") == "zh_CN"


class _FixedSource:
    """A credential source whose answers a test dictates; no JWKS network."""

    def __init__(self, principal: Principal) -> None:
        self._principal = principal

    def metadata(self):
        return {"authorization_servers": [CONSOLE.issuer]}

    async def verify(self, token: str) -> Principal | None:
        return self._principal if token == "browser-jwt" else None


async def test_console_route_verifies_the_access_cookie_with_the_existing_resolver():
    import httpx

    principal = Principal(subject="keycloak-sub", scopes=frozenset(SCOPES))
    app = _Assembly(CONSOLE, CONSOLE_SERVER, source=_FixedSource(principal)).app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=CONSOLE_SERVER.public_url) as client:
        anonymous = await client.get(PERMISSIONS_PATH)
        assert anonymous.status_code == 401
        assert "contact.contacts:read" not in anonymous.text

        with_cookie = await client.get(
            PERMISSIONS_PATH, cookies={CONSOLE.access_cookie: "browser-jwt"}
        )
        assert with_cookie.status_code == 200
        assert "contact.contacts:read" in with_cookie.text
        assert CONSOLE.issuer in with_cookie.text
        assert CONSOLE.audience in with_cookie.text
        assert CONSOLE.jwks_endpoint() in with_cookie.text
        assert "Not enumerated by this application" in with_cookie.text

        missing = await client.get(
            PERMISSIONS_PATH, cookies={CONSOLE.access_cookie: "tampered"}
        )
        assert missing.status_code == 401

        # Everything the web surface does not claim still reaches the assembly.
        assert (await client.get(PRM_PATH)).status_code == 200
