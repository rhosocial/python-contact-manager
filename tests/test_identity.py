"""Identity: one codebase, two systems, and one text owner key.

No PostgreSQL and no network: the standalone account store is an in-memory
SQLite database carrying ``rhosocial.user``'s identity tables, and the composed
application is driven in-process over ASGI.  What is asserted is the contract an
operator and an agent both depend on:

* a username and password establish a signed, host-only session;
* an opaque local token — minted by the library's issuer — is what an MCP caller
  presents, and ``whoami`` answers with the same text owner key the session
  resolved to;
* a disabled account, a revoked token and an expired token are all refused;
* a console deployment publishes the RFC 9728 document and builds no local
  identity at all;
* the schema is rendered qualified, and the owner column is text.

The address-book tables themselves are PostgreSQL-only DDL and are covered by
``test_offline.py`` (rendering) and ``test_live.py`` (behaviour).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import contact_manager.mcp_server as server_module
from contact_manager.config import (
    IdentityConfig,
    IdentitySystem,
    ServerConfig,
    get_web_config,
)
from contact_manager.credentials import ConsoleCredentials
from contact_manager.mcp_server import MCP_PATH, PRM_PATH, _Assembly, build_asgi_app
from contact_manager.models import (
    AsyncUserInfo,
    Contact,
    ContactPoint,
)
from contact_manager.scopes import READ, SCOPES, WRITE

LOCAL = IdentityConfig(system=IdentitySystem.LOCAL)
LOCAL_SERVER = ServerConfig(public_url="http://127.0.0.1:8000")
CONSOLE = IdentityConfig(
    system=IdentitySystem.AGENTPLANE,
    issuer="https://id.example.com/realms/rhosocial",
    audience="contact",
    resource="https://contact.example.com/mcp",
)
CONSOLE_SERVER = ServerConfig(public_url="https://contact.example.com")

#: The standalone resource identifier the token verifier is stamped with.
LOCAL_RESOURCE = LOCAL.resource_url(LOCAL_SERVER.public_url)


LOCAL_RESOURCE = LOCAL.resource_url(LOCAL_SERVER.public_url)


@asynccontextmanager
async def _no_database_lifespan(server):
    """A lifespan that starts the transport without opening a pool.

    The real one creates the process pool, which needs PostgreSQL.  A test that
    supplies the pool itself still needs the transport's session manager
    started, because a stateless request cannot be dispatched without it.
    """
    yield {}


@pytest.fixture
def local_app(offline_identity, run_app, monkeypatch):
    """The process's own standalone application, with its pool replaced.

    Deliberately **not** a bespoke assembly: the tools are registered on the
    module-level server at import, so a second assembly would serve none of
    them — an assertion against it would say nothing about the deployed
    application.  The lifespan is the real one, and the only thing replaced is
    ``create_pool``, which is what a deployment fills with PostgreSQL.
    """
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


async def _create_account(username: str, password: str, *, status: str = "active"):
    """A local account with a password credential, through the library helpers."""
    from rhosocial.user.models.identity.password import set_password_async
    from rhosocial.user.models.identity.profile import create_user_async

    user = await create_user_async(username, f"{username}@example.test", status=status)
    await set_password_async(user, password)
    return user


async def _mint_token(user_id: int, scopes=(READ,), expires_at=None) -> str:
    from rhosocial.user.models.identity.token import AsyncLocalTokenIssuer

    issued = await AsyncLocalTokenIssuer.issue(user_id, scopes, expires_at=expires_at)
    return issued.token


def _rpc(name: str, arguments: dict | None = None) -> dict:
    """A 2026-07-28 ``tools/call``.

    The modern single-exchange transport carries the protocol version and the
    client's declared capabilities in ``params._meta``; the SDK refuses a body
    without them, which is the required envelope rather than an error worth
    working around.
    """
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": name,
            "arguments": arguments or {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }


def _payload(response: httpx.Response) -> dict:
    """The JSON-RPC answer, whether it arrived as JSON or as one SSE event."""
    if "text/event-stream" in response.headers.get("content-type", ""):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:") :].strip())
        raise AssertionError(f"no SSE data in {response.text!r}")
    return response.json()


async def _mcp_headers(token: str, payload: dict) -> dict:
    """The headers a 2026-07-28 request carries.

    ``Mcp-Method`` and ``Mcp-Name`` repeat what the body says, and the
    transport refuses a request whose header and body disagree; a client that
    omitted them would be asking the server to guess where the tool name lives.
    """
    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": "2026-07-28",
        "mcp-method": payload["method"],
    }
    name = (payload.get("params") or {}).get("name")
    if name:
        headers["mcp-name"] = name
    return headers


async def _call_mcp(client: httpx.AsyncClient, token: str, payload: dict) -> dict:
    response = await client.post(
        MCP_PATH, headers=await _mcp_headers(token, payload), json=payload
    )
    assert response.status_code == 200, (response.status_code, response.text)
    return _payload(response)


def _tool_payload(answer: dict) -> dict:
    """The tool's own return value, out of a ``tools/call`` result.

    The SDK projects a tool's dict as JSON text in ``content`` (and, on
    newer transports, also as ``structuredContent``); a caller reads one of
    them, not the envelope.
    """
    result = answer["result"]
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for block in result.get("content") or ():
        if block.get("type") == "text":
            return json.loads(block["text"])
    raise AssertionError(f"no tool payload in {result!r}")


async def _login(client: httpx.AsyncClient, username: str, password: str) -> httpx.Response:
    """Drive the shipped sign-in form: GET for the CSRF cookie, then POST."""
    web = get_web_config()
    page = await client.get("/auth/login")
    assert page.status_code == 200
    csrf = client.cookies.get(web.csrf_cookie) or page.cookies.get(web.csrf_cookie)
    assert csrf, page.text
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


# ── The standalone sign-in ───────────────────────────────────────────────────


async def test_username_login_establishes_a_session(local_app, offline_identity):
    web = get_web_config()
    user = await _create_account("alice", "correct horse")
    async with local_app() as client:
        response = await _login(client, "alice", "correct horse")
        assert response.status_code == 303
        cookie = client.cookies.get(web.session_cookie)
        assert cookie, "the sign-in set no session cookie"
        # Host-only: the session cookie carries no Domain= attribute, so no
        # parent-domain container can read it.
        session_cookie = [
            header for header in response.headers.get_list("set-cookie")
            if header.startswith(web.session_cookie)
        ]
        assert session_cookie and "domain=" not in session_cookie[0].lower()
        login = await client.get("/auth/login", follow_redirects=False)
        assert login.status_code == 303, "a valid session skips the form"
        state = await client.get("/auth/session")
        assert state.status_code == 200
        document = state.json()
        assert document["signed_in"] is True
        assert document["user_id"] == str(user.id)
        assert document["username"] == "alice"

    # The same cookie, verified by the object the routes use.
    from contact_manager.standalone import StandaloneIdentity

    stack = StandaloneIdentity(
        resource=LOCAL_RESOURCE, pool=lambda: offline_identity, connection=None
    )
    surface = stack.login_surface(web)
    session = await surface.verifier.verify(cookie)
    assert session is not None
    assert session.subject == str(user.id)


async def test_a_wrong_password_does_not_establish_a_session(local_app, offline_identity):
    web = get_web_config()
    await _create_account("alice", "correct horse")
    async with local_app() as client:
        assert (await _login(client, "alice", "wrong")).status_code == 401
        assert client.cookies.get(web.session_cookie) is None
        state = await client.get("/auth/session")
        assert state.status_code == 401
        assert state.json() == {"signed_in": False}


async def test_a_tampered_session_cookie_is_refused(local_app, offline_identity):
    web = get_web_config()
    await _create_account("alice", "correct horse")
    async with local_app() as client:
        assert (await _login(client, "alice", "correct horse")).status_code == 303
        cookie = client.cookies.get(web.session_cookie)
        client.cookies.set(web.session_cookie, cookie[:-3] + "abc")
        state = await client.get("/auth/session")
        assert state.status_code == 401


async def test_the_login_page_speaks_six_languages_and_flips_for_arabic(local_app):
    """The page's own strings travel with the library; the shell owns the
    direction.  Arabic must render ``dir="rtl"`` rather than an LTR page with
    an Arabic body."""
    async with local_app() as client:
        for tag, marker in (
            ("en", "Sign in"),
            ("zh-TW", "登录"),
            ("fr", "Se connecter"),
            ("ru", "Войти"),
            ("es", "Iniciar sesión"),
        ):
            response = await client.get("/auth/login", headers={"accept-language": tag})
            assert response.status_code == 200, tag
            assert marker in response.text, (tag, marker)
        arabic = await client.get("/auth/login", headers={"accept-language": "ar"})
        assert 'dir="rtl"' in arabic.text


async def test_an_explicit_language_choice_is_remembered(local_app):
    web = get_web_config()
    async with local_app() as client:
        response = await client.get("/locale", params={"lang": "ar", "next": "/auth/login"})
        assert response.status_code == 303
        assert client.cookies.get(web.locale_cookie) == "ar"
        page = await client.get("/auth/login")
        assert 'dir="rtl"' in page.text
        unknown = await client.get("/locale", params={"lang": "de"})
        assert unknown.status_code == 404


# ── The local token on the MCP path ─────────────────────────────────────────


async def test_a_local_token_calls_mcp_as_the_same_user(local_app, offline_identity):
    user = await _create_account("alice", "correct horse")
    token = await _mint_token(user.id, SCOPES)
    async with local_app() as client:
        answer = await _call_mcp(client, token, _rpc("whoami"))
        result = _tool_payload(answer)
        assert result["user_id"] == str(user.id)
        assert result["username"] == "alice"
        assert sorted(result["scopes"]) == sorted(SCOPES)


async def test_a_read_only_token_is_refused_a_write(local_app, offline_identity):
    user = await _create_account("alice", "correct horse")
    token = await _mint_token(user.id, (READ,))
    async with local_app() as client:
        payload = _rpc("create_contact", {"name": "x"})
        refused = await client.post(
            MCP_PATH, headers=await _mcp_headers(token, payload), json=payload
        )
        assert refused.status_code == 403
        assert refused.json()["error"] == "insufficient_scope"
        assert f'scope="{WRITE}"' in refused.headers["www-authenticate"]


async def test_disabled_account_refuses_the_session_and_the_token(
    local_app, offline_identity
):
    web = get_web_config()
    user = await _create_account("alice", "correct horse")
    token = await _mint_token(user.id, SCOPES)
    async with local_app() as client:
        assert (await _login(client, "alice", "correct horse")).status_code == 303
        assert (await client.get("/auth/session")).status_code == 200
        # Disabling takes effect on the next request: every verifier re-reads
        # the profile row.
        info = (await AsyncUserInfo.query().where(AsyncUserInfo.c.user_id == user.id).all())[0]
        info.status = "disabled"
        await info.save()
        assert (await client.get("/auth/session")).status_code == 401
        payload = _rpc("whoami")
        refused = await client.post(
            MCP_PATH, headers=await _mcp_headers(token, payload), json=payload
        )
        assert refused.status_code == 401
    assert web.session_cookie


async def test_revoked_token_is_refused(local_app, offline_identity):
    from rhosocial.user.models.identity.token import AsyncLocalTokenIssuer

    user = await _create_account("alice", "correct horse")
    token = await _mint_token(user.id, SCOPES)
    async with local_app() as client:
        assert _tool_payload(await _call_mcp(client, token, _rpc("whoami")))
        await AsyncLocalTokenIssuer.revoke(token=token)
        payload = _rpc("whoami")
        refused = await client.post(
            MCP_PATH, headers=await _mcp_headers(token, payload), json=payload
        )
        assert refused.status_code == 401


async def test_expired_token_is_refused(local_app, offline_identity):
    user = await _create_account("alice", "correct horse")
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    token = await _mint_token(user.id, SCOPES, expires_at=past)
    async with local_app() as client:
        payload = _rpc("whoami")
        refused = await client.post(
            MCP_PATH, headers=await _mcp_headers(token, payload), json=payload
        )
        assert refused.status_code == 401


async def test_an_unknown_token_is_refused(local_app):
    async with local_app() as client:
        payload = _rpc("whoami")
        refused = await client.post(
            MCP_PATH, headers=await _mcp_headers("not-a-token", payload), json=payload
        )
        assert refused.status_code == 401


# ── The protected-resource document, per mode ───────────────────────────────


async def test_standalone_publishes_no_protected_resource_metadata():
    """No authorization server exists, so a 404 is the honest answer: a
    document naming one would send a client to a host that cannot issue.

    Answered before authentication and before the transport, so no lifespan and
    no database are involved.
    """
    app = build_asgi_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=LOCAL_SERVER.public_url) as client:
        response = await client.get(PRM_PATH)
    assert response.status_code == 404


async def test_console_publishes_the_issuer_and_the_full_vocabulary():
    async def _unreachable(_uri: str):
        raise AssertionError("discovery must not fetch the JWKS")

    from rhosocial.agentplane.security import AsyncJwksCache

    endpoint = CONSOLE.jwks_endpoint()
    cache = AsyncJwksCache(endpoint, fetch=_unreachable)
    source = ConsoleCredentials.over(CONSOLE, cache)
    app = _Assembly(CONSOLE, CONSOLE_SERVER, source=source).app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=CONSOLE_SERVER.public_url
    ) as client:
        response = await client.get(PRM_PATH)
    assert response.status_code == 200
    document = response.json()
    assert document["resource"] == CONSOLE.resource
    assert document["authorization_servers"] == [CONSOLE.issuer]
    assert document["jwks_uri"] == endpoint
    assert sorted(document["scopes_supported"]) == sorted([READ, WRITE])


# ── A console deployment keeps no local identity ────────────────────────────


def test_console_never_constructs_the_local_stack():
    assembly = _Assembly(CONSOLE, CONSOLE_SERVER)
    assert assembly.standalone is None
    # The console verifier is the framework's JWT verifier over a key cache....
    assert assembly.verifier is assembly.source
    assert assembly.verifier.algorithms


def test_console_startup_imports_neither_the_local_stack_nor_the_web_extra():
    """A console process has no account store and no sign-in page.  Asserted in
    a fresh interpreter, because this test session has imported both for the
    standalone cases above."""
    env = dict(os.environ)
    for name in ("RHOSOCIAL_CONTACT_IDENTITY_SYSTEM", "RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER"):
        env.pop(name, None)
    env["RHOSOCIAL_CONTACT_IDENTITY_SYSTEM"] = "agentplane"
    env["RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER"] = "https://id.example.com/realms/rhosocial"
    env["RHOSOCIAL_CONTACT_PUBLIC_URL"] = "https://contact.example.com"
    script = (
        "import sys\n"
        "import contact_manager.mcp_server as m\n"
        "a = m._Assembly()\n"
        "print(a.standalone is None)\n"
        "print('contact_manager.standalone' in sys.modules)\n"
        "print('fastapi' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "False", "False"], result.stdout


# ── The schema: qualified, and text-keyed ───────────────────────────────────


def _statements(offline_backend, schema=None) -> list[str]:
    from contact_manager.models.impl.postgres import SchemaStatements

    plan = SchemaStatements(offline_backend.dialect, schema)
    return [statement.to_sql()[0] for statement in plan.create()]


def test_the_schema_is_rendered_qualified(offline_backend):
    sql = _statements(offline_backend, "cm")
    joined = "\n".join(sql)
    assert 'CREATE SCHEMA IF NOT EXISTS "cm"' in joined
    # The library's tables and their foreign keys are in the same schema.
    assert 'CREATE TABLE "cm"."users"' in joined
    assert 'REFERENCES "cm"."users"("id")' in joined
    assert 'CREATE TABLE "cm"."user_infos"' in joined
    assert 'CREATE TABLE "cm"."password_auths"' in joined
    assert 'CREATE TABLE "cm"."local_tokens"' in joined
    # ...and so are this service's own, including the point -> contact key.
    assert 'CREATE TABLE IF NOT EXISTS "cm"."cm_contacts"' in joined
    assert 'CREATE TABLE IF NOT EXISTS "cm"."cm_contact_points"' in joined
    assert 'REFERENCES "cm"."cm_contacts"("id")' in joined
    # An index names an unqualified index on a qualified table.
    assert 'ON "cm"."cm_contacts" (' in joined


def test_without_a_schema_the_names_stay_unqualified(offline_backend):
    sql = "\n".join(_statements(offline_backend))
    assert 'CREATE TABLE "users"' in sql
    assert 'CREATE TABLE IF NOT EXISTS "cm_contacts"' in sql
    assert '"cm"."users"' not in sql


def test_the_owner_key_is_text_in_both_modes(offline_backend):
    """A mode change is a deployment change, not a schema change."""
    from contact_manager.models.impl.postgres.schema import (
        create_contact_points_table,
        create_contacts_table,
    )

    for factory in (create_contacts_table, create_contact_points_table):
        sql = factory(offline_backend.dialect).to_sql()[0]
        assert '"user_id" TEXT NOT NULL' in sql
    contacts = create_contacts_table(offline_backend.dialect).to_sql()[0]
    assert '"users"' not in contacts, "a foreign key would be a projection table in disguise"


def test_a_query_and_a_write_carry_the_text_subject(offline_backend, as_user):
    with as_user("42"):
        sql, params = Contact.query().to_sql()
        point_sql, _params = ContactPoint.query().to_sql()
        contact = Contact(name="张三")
        data = contact._prepare_save_data()
    assert '"user_id" = %s' in sql
    assert '"user_id" = %s' in point_sql
    assert "42" in params
    assert data["user_id"] == "42"
    assert isinstance(data["user_id"], str)
