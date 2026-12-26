"""MCP server exposing address book tools over Streamable HTTP.

Identity arrives as a bearer token in the ``Authorization`` header.  Two
identity systems are possible, selected by the deployment and never by a
request:

* ``agentplane`` (console) 鈥?agentplane's security kernel verifies a Keycloak
  JWT locally against a cached JWKS; the row owner is the token's ``sub``.
* ``local`` (standalone) 鈥?the token is opaque and resolves against
  ``local_tokens`` (``rhosocial.user``'s table); the row owner is that local
  user's id, written as text.

Either way the SDK publishes the verified subject on a request-scoped ContextVar
before any tool runs, so tools never see a token and never take an identity
argument 鈥?``Contact``'s query class reads the verified subject through
:func:`contact_manager.identity.current_user_id`.

The HTTP surface is assembled by agentplane's ``build_mcp_app``: the RFC 9728
protected-resource document, the per-tool 403 with its ``scope=`` challenge,
and the request-body cap all come from that one assembly, so this service
cannot drift from the rest of the family on any of them.

A ``local`` deployment adds one thing above the assembly: the library's
standalone sign-in surface, mounted on this process's own origin so a human can
obtain a session cookie 鈥?and, through the CLI's management commands, a local
token for MCP clients.  A ``console`` deployment builds no local identity at all.

No MCP tool may enumerate across users.  ``Contact.unscoped()`` and
``ContactPoint.unscoped()`` exist for management code only; exposing them as
tools would be an address-book dump, and the identity tables are the library's
and are never reachable from a tool.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.context import ServerMiddleware
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from rhosocial.agentplane.security.config import (
    HEALTH_PATH,
    MCP_PATH,
    PRM_PATH,
    ServiceConfig,
)
from rhosocial.agentplane.shell.mcp import auth_settings, build_mcp_app

from .auth import MCP_TOOL_SCOPES
from .config import (
    DEFAULT_SESSION_SAMESITE,
    IdentityConfig,
    ServerConfig,
    configure_logging,
    get_identity_config,
    get_server_config,
    get_uvicorn_log_level,
    get_web_config,
    get_worker_count,
)
from .credentials import ConsoleCredentials, ScopedVerifier
from .db import close_pool, create_pool, request_scope
from .identity import current_user_id
from .manifest import AgentAppManifest
from .models import AsyncUserInfo, Contact, ContactPoint
from .permissions import DeclarationCatalogue, PermissionCatalogue
from .scopes import APP_ID, SCOPES
from .vcard import VCardError, VCardService

MANIFEST_PATH = AgentAppManifest.PATH
LIVE_PATH = "/livez"
READY_PATH = "/readyz"
#: ``HEALTH_PATH`` comes from the agentplane assembly rather than being copied
#: here: it is the path the framework answers, and a second literal would be a
#: second thing to keep in step.  This service treats it as an alias of
#: :data:`READY_PATH` 鈥?existing deployments and clients already probe it, and
#: it asks the same question (can this instance serve?).

log = logging.getLogger(__name__)


class _ProcessState:
    """Holds the process's connection pool, set by the lifespan.

    The ASGI wrapper and the middleware are both constructed *before* the
    lifespan runs, so neither can take the pool as a constructor argument. A
    module-level ``_POOL`` with a ``global`` is the other way to solve that, and
    it hides two things: which object owns the pool, and that a reader may see
    it as ``None`` before the lifespan has run. Naming the holder makes both
    explicit at every read.

    The alternative -- reading the pool off the ``MCPServer`` -- does not work
    either, because the wrapper is built by ``_Assembly.app`` and the server by
    ``_Assembly.__init__``, and neither holds a reference to the other.
    """

    __slots__ = ("pool",)

    def __init__(self) -> None:
        self.pool: Any = None


STATE = _ProcessState()


@asynccontextmanager
async def process_lifespan(server: MCPServer) -> AsyncIterator[dict]:
    configure_logging()
    STATE.pool = await create_pool()
    try:
        # The schema is a deploy step (`contact-manager-setup-db`, which applies
        # the named migrations through the backend CLI), never a boot step: an
        # application process that is allowed to write DDL turns every restart
        # into a schema change, and several instances booting at once would
        # contend on the same lock.
        log.info("schema provisioning is the deploy step; nothing is created here")
        yield {}
    finally:
        await close_pool(STATE.pool)


class _ServiceEndpoints:
    """The unauthenticated GETs this service answers itself.

    Everything else 鈥?the RFC 9728 protected-resource document, the per-tool
    403 and the request-body cap 鈥?is served by the agentplane assembly built
    in :meth:`_Assembly.app`, so there is exactly one implementation of each
    and it is the one the rest of the family runs.

    What is left here is the part that is specific to this application:

    * the ``AppManifest`` the management plane reads
      (``/.well-known/agent-app.json``);
    * ``/livez`` 鈥?zero I/O, because a liveness failure means "restart me" and
      must not be caused by something a restart cannot fix;
    * ``/readyz`` 鈥?one database round trip, because a process that is running
      but cannot answer a single tool call must be taken out of rotation;
    * ``/healthz`` 鈥?an alias of ``/readyz``: existing deployments and clients
      already probe it, and it asks the same question.

    It sits outside the assembly so these answers cannot be acquired by a
    request the assembly would have refused: the probes carry no credential,
    and the manifest names permissions, never a token.
    """

    __slots__ = ("_app", "_health_paths", "_manifest", "_server")

    def __init__(
        self, app: Any, server: ServerConfig, identity: IdentityConfig
    ) -> None:
        self._app = app
        self._server = server
        # Built once: the document changes only when the process's settings do.
        self._manifest = AgentAppManifest(server, identity).build()
        self._health_paths = (READY_PATH, HEALTH_PATH)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "GET":
            await self._app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == MANIFEST_PATH:
            await self._send_json(send, 200, self._manifest.document())
            return
        if path == LIVE_PATH:
            # Deliberately zero I/O: no pool, no database, no clock.
            await self._send_json(send, 200, {"status": "ok"})
            return
        if path in self._health_paths:
            await self._send_readiness(send)
            return
        await self._app(scope, receive, send)

    async def _send_readiness(self, send) -> None:
        """Report whether this process can actually serve.

        ``STATE.pool is None`` means the lifespan has not run, which is the
        normal answer while the process is still starting.  Once there is a
        pool, the database is probed with ``ping`` (``SELECT 1``).

        The probe borrows from the same pool the tool calls use, so a saturated
        pool delays it 鈥?there is no reserved spare connection, because an idle
        one is exactly what ``CONTACT_POOL_MAX`` exists to bound.  Any
        exception is swallowed: a probe that raised would surface as a 500 from
        uvicorn rather than the 503 a load balancer needs to see.
        """
        healthy = False
        pool = STATE.pool
        if pool is not None:
            try:
                async with request_scope(pool) as backend:
                    healthy = bool(await backend.ping())
            except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
                log.warning("readiness check failed: %s", exc)
        await self._send_json(
            send,
            200 if healthy else 503,
            {"status": "ok" if healthy else "unavailable"},
        )

    @staticmethod
    async def _send_json(send, status: int, payload: dict) -> None:
        """Emit one complete JSON response.

        These answers are produced here rather than by the SDK because they
        have to happen outside dispatch: a status code is only available at the
        ASGI layer, and the SDK's own error paths would answer 200 with a
        JSON-RPC error body, which is not what a health check or the management
        plane reads.
        """
        raw = json.dumps(payload).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": raw})

class _PooledConnectionMiddleware(ServerMiddleware):
    """Gives every inbound request its own pooled connection.

    A public server handles requests concurrently, so the connection has to be
    scoped to the request rather than to the process: one process-wide
    connection would interleave concurrent tool calls and their transactions.
    :func:`contact_manager.db.request_scope` uses the pool's per-task
    ContextVar, so two requests cannot overwrite each other's binding.
    """

    async def __call__(self, ctx, call_next):
        if STATE.pool is None:
            return await call_next(ctx)
        async with request_scope(STATE.pool):
            return await call_next(ctx)


class _Assembly:
    """Everything the process builds once, for the identity mode it selected.

    One object rather than several module-level names, because these pieces have
    to agree with each other and there must be exactly one of each: two credential
    sources would mean two JWKS fetch schedules for one set of keys, and a server
    built with a different verifier than the scope gate would verify the same
    token twice.

    Nothing here touches the network or the database: the JWKS cache fetches on
    the first request that needs a key, and the pool is created by the lifespan.
    The local branch builds the account-state source and the token verifier but
    not the login surface 鈥?that one needs the session secret, which belongs to
    the application, not to the transport.
    """

    __slots__ = (
        "identity",
        "resource",
        "server",
        "server_config",
        "source",
        "standalone",
        "verifier",
    )

    def __init__(
        self,
        identity: IdentityConfig | None = None,
        server_config: ServerConfig | None = None,
        *,
        source: Any = None,
        lifespan: Any = None,
    ) -> None:
        self.identity = identity or get_identity_config()
        self.server_config = server_config or get_server_config()
        #: RFC 8707 identifier of the MCP endpoint: what a client dials and what
        #: the authorization server binds the token's ``aud`` to.
        self.resource = self.identity.resource_url(self.server_config.public_url)
        self.standalone: Any = None
        if not self.identity.is_console:
            # Imported here, never at module scope: a console deployment must
            # not even construct a local account source.
            from .standalone import StandaloneIdentity

            self.standalone = StandaloneIdentity(
                resource=self.resource,
                pool=lambda: STATE.pool,
                connection=request_scope,
            )
        self.source, self.verifier = self._credential_source(source)
        self.server = MCPServer(
            "contact-manager",
            instructions=(
                "Address book, scoped to the authenticated user. A contact has one "
                "identity (name, company, title, birthday, note, tags) and any number "
                "of contact points -- phone numbers, emails, instant messaging ids, "
                "postal addresses -- each with its own kind. "
                "Use get_contact_card to read a person whole; use list_contacts and "
                "search_contacts to find them; add_contact_point and friends to edit "
                "how they can be reached. Search matches names, pinyin, company, note "
                "and contact point values. "
                "Every tool sees only the caller's own contacts; call whoami to see "
                "who you are acting for."
            ),
            lifespan=lifespan or process_lifespan,
            middleware=[_PooledConnectionMiddleware()],
            # The one verifier: agentplane's JwtTokenVerifier in console mode,
            # the library's local-token verifier in standalone mode.  Both come
            # from the same object the scope gate above the SDK resolves
            # through, so a request verifies once.
            token_verifier=self.verifier,
            auth=auth_settings(
                self.identity.issuer_url(self.server_config.public_url),
                self.resource,
            ),
        )

    def _credential_source(self, injected: Any) -> tuple[Any, Any]:
        """The credential source and the object the SDK is handed.

        A source the deployment built is used as-is when it already speaks the
        SDK's dialect (the console JWT verifier), and wrapped in
        :class:`ScopedVerifier` otherwise.  An injected source 鈥?a test's fixed
        answers 鈥?is wrapped too, whatever the mode, so it gets agentplane's
        memoised projection instead of a second implementation.
        """
        if injected is not None:
            return injected, ScopedVerifier(injected)
        if self.identity.is_console:
            verifier = ConsoleCredentials.build(self.identity)
            return verifier, verifier
        return self.standalone.tokens, ScopedVerifier(
            self.standalone.tokens,
            pool=lambda: STATE.pool,
            connection=request_scope,
        )

    def service_config(self) -> ServiceConfig:
        """This service's MCP description: vocabulary, tool map, resource.

        ``MCP_TOOL_SCOPES`` includes ``whoami`` spelled as ``NO_SCOPE``:
        agentplane's policy refuses a tool name absent from the map, so the one
        tool that needs no scope still has to be declared.
        """
        return ServiceConfig(
            scopes=SCOPES,
            tool_scopes=MCP_TOOL_SCOPES,
            resource=self.resource,
            service_name="contact-manager",
        )

    def transport_security(self) -> TransportSecuritySettings:
        """The Host/Origin allowlist the SDK's DNS-rebinding guard checks.

        DNS-rebinding protection is only switched on automatically for a
        loopback bind host, so on a real hostname it has to be passed
        explicitly or the endpoint is left unprotected.
        """
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=self.server_config.effective_allowed_hosts(),
            allowed_origins=self.server_config.effective_allowed_origins(),
        )

    def _permissions_surface(self) -> Any:
        """The read-only management surface hosting /admin/permissions.

        Only this composition root selects the browser credential: the local
        signed session in standalone mode, or the shared access-token cookie
        verified by the same JWKS verifier as MCP in console mode.  The page
        itself never branches on identity mode.
        """
        from .permissions_web import PermissionsWebSurface

        catalogue = DeclarationCatalogue(
            server=self.server_config,
            identity=self.identity,
            manifest=AgentAppManifest(self.server_config, self.identity),
        )
        translations = PermissionCatalogue()
        if self.standalone is not None:
            web = get_web_config()
            surface = self.standalone.login_surface(web)

            async def _local_browser(request: Any) -> bool:
                cookie = request.cookies.get(web.session_cookie, "")
                return await surface.verifier.verify(cookie) is not None

            return PermissionsWebSurface(
                catalogue=catalogue,
                translations=translations,
                locale_cookie=web.locale_cookie,
                locale_secure=web.session_secure,
                locale_samesite=web.session_samesite,
                authenticate=_local_browser,
                sign_in_url=surface.login_path,
            )

        identity = self.identity

        async def _console_browser(request: Any) -> bool:
            cookie = request.cookies.get(identity.access_cookie, "")
            return await self.verifier.verify(cookie) is not None

        return PermissionsWebSurface(
            catalogue=catalogue,
            translations=translations,
            locale_cookie=f"{APP_ID}_locale",
            locale_secure=self.server_config.scheme != "http",
            locale_samesite=DEFAULT_SESSION_SAMESITE,
            authenticate=_console_browser,
            sign_in_url="",
        )

    def app(self) -> Any:
        """The ASGI application: this service's endpoints over the assembly.

        Both modes host the read-only permission declaration page on this
        origin.  Everything the web surface does not claim -- ``/mcp``, the
        RFC 9728 document, probes -- reaches the same agentplane assembly.
        """
        mcp_app = build_mcp_app(
            self.server,
            config=self.service_config(),
            # The same source object the server verifies with: the scope
            # gate resolves the credential first, and the SDK then answers
            # from the request-scope memo instead of verifying twice.
            verifier=self.verifier,
            mcp_path=MCP_PATH,
            # This service keeps no per-user projection row: identity is the
            # credential's subject, so there is nothing to resolve or create.
            resolve_projection=False,
            transport_security=self.transport_security(),
        )
        surface = self._permissions_surface()
        if self.standalone is not None:
            app = self.standalone.app(
                mcp_app,
                web=get_web_config(),
                resource=self.resource,
                permissions_router=surface.permissions_router(),
            )
        else:
            from .routing import WebAndMcp

            app = WebAndMcp(
                surface.app(),
                mcp_app,
                paths=surface.WEB_PATHS,
                prefixes=surface.WEB_PREFIXES,
            )
        return _ServiceEndpoints(app, self.server_config, self.identity)


ASSEMBLY = _Assembly()

#: The server the tool decorators below register on.  Built from the process's
#: own settings, so a console deployment's tools are served behind the console
#: verifier and a standalone deployment's behind its token table.
mcp = ASSEMBLY.server


def _parse_date(raw: str) -> date:
    """Parse an ISO 8601 date, raising ``ValueError`` on anything else.

    A tool raising is how the SDK reports bad input to the model, which is the
    right place for it 鈥?the alternative is returning ``{"error": ...}``, which
    reads like a missing row rather than a malformed argument.
    """
    return date.fromisoformat(raw.strip())


# 鈹€鈹€ Serialisation 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


def _point_to_dict(p: ContactPoint) -> dict:
    return {
        "id": p.id,
        "kind": p.kind,
        "value": p.value,
        "label": p.label,
        "is_primary": p.is_primary,
    }


def _group_points(points: list | None) -> dict:
    """Group contact points by kind, primary first inside each group.

    Grouping is done here rather than in SQL: it is presentation, it keeps the
    derived field a flat list, and it means one shape is produced whether the
    points arrived from the ``point_list`` subquery or from a second query.
    """
    grouped: dict = {}
    for raw in points or ():
        entry = _point_to_dict(raw) if isinstance(raw, ContactPoint) else dict(raw)
        grouped.setdefault(entry["kind"], []).append(entry)
    return grouped


def _contact_to_dict(c, points: list | None = None) -> dict:
    """Render a contact.

    ``points`` is only meaningful when the caller passed ``derived=True``; without
    it the entry is absent rather than an empty dict, so "not loaded" cannot be
    mistaken for "loaded and has none".
    """
    data = {
        "id": c.id,
        "name": c.name,
        "company": c.company,
        "title": c.title,
        "department": c.department,
        "birthday": c.birthday.isoformat() if c.birthday else None,
        "age": c.age,
        "note": c.note,
        "avatar_url": c.avatar_url,
        "is_favorite": c.is_favorite,
        "tags": c.tags or [],
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }
    if points is not None:
        data["points"] = _group_points(points)
    return data


async def _resolve_contact(contact_id: int) -> tuple[Contact | None, dict | None]:
    """Load one of the caller's contacts, or an error payload.

    Every path that takes a contact id goes through here.  ``Contact.find_one``
    is user-scoped, so another user's id reads as not-found rather than
    forbidden 鈥?no probing for which ids exist.
    """
    contact = await Contact.find_one(contact_id)
    if contact is None:
        return None, {"error": f"Contact {contact_id} not found"}
    return contact, None


async def _resolve_point(point_id: int) -> tuple[ContactPoint | None, dict | None]:
    """Load one of the caller's contact points, or an error payload."""
    point = await ContactPoint.find_one(point_id)
    if point is None:
        return None, {"error": f"Contact point {point_id} not found"}
    return point, None


# 鈹€鈹€ Tools 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


@mcp.tool()
async def whoami() -> dict:
    """Report which user this session is acting as, and what the token may do.

    Returns the authenticated user's id and username together with the scopes
    granted to the presented token. Useful for confirming the session is
    operating on the right account.

    ``user_id`` is the row-owner key the session writes with: the token's
    ``sub`` in a console deployment, a local user id written as text in a
    standalone one.  The username is reported only by a deployment that owns a
    local directory (``rhosocial.user``'s ``user_infos``); a console deployment
    has no local profile row of its own and answers ``None`` rather than reading
    one it does not maintain.
    """
    token = get_access_token()
    user_id = current_user_id()
    username = None
    if not ASSEMBLY.identity.is_console:
        try:
            local_id = int(user_id)
        except (TypeError, ValueError):
            local_id = None
        if local_id is not None:
            rows = (
                await AsyncUserInfo.query()
                .where(AsyncUserInfo.c.user_id == local_id)
                .all()
            )
            username = rows[0].username if rows else None
    return {
        "user_id": user_id,
        "username": username,
        "client_id": token.client_id if token else None,
        "scopes": list(token.scopes) if token else [],
        "expires_at": token.expires_at.isoformat()
        if token and token.expires_at
        else None,
    }


@mcp.tool()
async def get_contact(contact_id: int) -> dict:
    """Get one of the authenticated user's contacts by ID, without its details.

    Args:
        contact_id: The numeric ID of the contact.

    Returns:
        The contact as a dictionary, or an error message if it does not exist or
        belongs to another user. Use get_contact_card to also get the contact
        points.
    """
    contact, error = await _resolve_contact(contact_id)
    if error is not None:
        return error
    return _contact_to_dict(contact)


@mcp.tool()
async def get_contact_card(contact_id: int) -> dict:
    """Get one contact whole: identity plus every way to reach them, in one call.

    This is the tool to reach for by default. Reading a person through
    get_contact followed by a separate point lookup costs extra round trips and
    tends to leave the caller with a half-filled record.

    Contact points come back grouped by kind (mobile, email, im, ...), with the
    primary one first inside each group.

    Args:
        contact_id: The numeric ID of the contact.

    Returns:
        The contact as a dictionary including a "points" mapping, or an error
        message if it does not exist or belongs to another user.
    """
    contact, error = await _resolve_contact(contact_id)
    if error is not None:
        return error
    card = await Contact.find_one(contact_id, derived=True)
    return _contact_to_dict(card or contact, card.point_list if card else None)


@mcp.tool()
async def list_contacts(
    page: int = 1,
    page_size: int = 20,
    company: str | None = None,
    tag: str | None = None,
    favorite: bool | None = None,
    keyword: str | None = None,
    sort_by: str = "name_normalized",
    sort_order: str = "asc",
) -> dict:
    """List the authenticated user's contacts with pagination, filtering, sorting.

    Args:
        page: Page number (1-based). Default: 1.
        page_size: Number of items per page, 1-100. Default: 20.
        company: Filter by exact company name.
        tag: Filter to contacts carrying this tag.
        favorite: Filter to favourites (true) or non-favourites (false).
        keyword: Match against name, pinyin and company.
        sort_by: Field to sort by. Default: name_normalized.
        sort_order: Sort direction (asc or desc). Default: asc.

    Returns:
        Dictionary with items, total count, current page, and page size.
    """
    items, total, page, page_size = await Contact.list_page(
        page=page,
        page_size=page_size,
        company=company,
        tag=tag,
        favorite=favorite,
        keyword=keyword,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return {
        "items": [_contact_to_dict(c) for c in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size if page_size > 0 else 0,
    }


@mcp.tool()
async def search_contacts(
    keyword: str,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """Search the authenticated user's contacts by keyword.

    Matches the name as written, its pinyin (so "zhangsan" and "zs" both find
    寮犱笁), the pinyin initials, the company, the note, and every contact point
    value -- so a phone number or an email address is a valid search term.

    Results are ordered by name. Paginated: the response reports whether more
    matches exist rather than a total count, so a full page is never mistaken for
    the whole result set.

    Args:
        keyword: Search term.
        page: Page number (1-based). Default: 1.
        page_size: Items per page, 1-100. Default: 20.

    Returns:
        Dictionary with items, has_more, page, and page_size. If has_more is
        true, call again with the next page.
    """
    items, has_more = await Contact.search(keyword, page=page, page_size=page_size)
    return {
        "items": [_contact_to_dict(c) for c in items],
        "has_more": has_more,
        "page": page,
        "page_size": page_size,
    }


@mcp.tool()
async def create_contact(
    name: str,
    company: str | None = None,
    title: str | None = None,
    department: str | None = None,
    birthday: str | None = None,
    note: str | None = None,
    is_favorite: bool = False,
    tags: list | None = None,
    mobile: str | None = None,
    email: str | None = None,
    wechat: str | None = None,
    address: str | None = None,
) -> dict:
    """Create a new contact owned by the authenticated user.

    The first few contact points can be supplied inline. Taking them here rather
    than forcing a follow-up call is the difference between one tool call and
    three when a caller is adding a person they just met.

    Duplicate names are allowed and common. If contacts with the same name
    already exist, the response includes "possible_duplicates" so the caller can
    decide whether to add to one of them; nothing is blocked and nothing is
    merged automatically.

    Args:
        name: Contact name (required, non-empty).
        company: Company or organisation.
        title: Job title.
        department: Department within the company.
        birthday: Date of birth, ISO 8601 (e.g. "1990-05-17").
        note: Free-form notes.
        is_favorite: Mark as a favourite. Default: false.
        tags: List of tag strings.
        mobile: Mobile phone number, added as a "mobile" point.
        email: Email address, added as an "email" point.
        wechat: WeChat or other instant messaging id, added as an "im" point.
        address: Postal address, added as an "address" point.

    Returns:
        The created contact as a dictionary, including any possible_duplicates.
    """
    contact = Contact(
        name=name,
        company=company,
        title=title,
        department=department,
        note=note,
        is_favorite=is_favorite,
        tags=tags or [],
    )
    if birthday:
        contact.birthday = _parse_date(birthday)
    await contact.save()

    added = []
    for kind, value in (
        ("mobile", mobile),
        ("email", email),
        ("im", wechat),
        ("address", address),
    ):
        if value:
            # contact_id comes from the contact we just resolved, never from the
            # caller 鈥?there is no caller-supplied id on this path at all.
            point = ContactPoint(contact_id=contact.id, kind=kind, value=value)
            await point.save()
            added.append(_point_to_dict(point))

    result = _contact_to_dict(contact)
    if added:
        result["points"] = _group_points(added)

    duplicates = await Contact.find_same_name(name, exclude_id=contact.id)
    if duplicates:
        result["possible_duplicates"] = [
            {"id": d.id, "name": d.name, "company": d.company} for d in duplicates
        ]
    return result


@mcp.tool()
async def update_contact(
    contact_id: int,
    name: str | None = None,
    company: str | None = None,
    title: str | None = None,
    department: str | None = None,
    birthday: str | None = None,
    note: str | None = None,
    is_favorite: bool | None = None,
    tags: list | None = None,
) -> dict:
    """Update one of the authenticated user's contacts. Only provided fields change.

    Renaming recomputes the stored pinyin and normalised name in the same
    statement, so a search never sees a stale index entry.

    Args:
        contact_id: The numeric ID of the contact to update.
        name: New name.
        company: New company or organisation.
        title: New job title.
        department: New department.
        birthday: New date of birth, ISO 8601.
        note: New notes.
        is_favorite: New favourite flag.
        tags: New list of tags.

    Returns:
        The updated contact as a dictionary, or an error message if it does not
        exist or belongs to another user.
    """
    contact, error = await _resolve_contact(contact_id)
    if error is not None:
        return error
    if name is not None:
        contact.name = name
    if company is not None:
        contact.company = company
    if title is not None:
        contact.title = title
    if department is not None:
        contact.department = department
    if birthday is not None:
        contact.birthday = _parse_date(birthday)
    if note is not None:
        contact.note = note
    if is_favorite is not None:
        contact.is_favorite = is_favorite
    if tags is not None:
        contact.tags = tags
    await contact.save()
    return _contact_to_dict(contact)


@mcp.tool()
async def delete_contact(contact_id: int) -> dict:
    """Soft-delete one of the authenticated user's contacts.

    The contact disappears from every read path, together with its contact
    points. The row is kept, so its id is never reused and the deletion is
    visible to whoever administers the database.

    Args:
        contact_id: The numeric ID of the contact to delete.

    Returns:
        Confirmation message or error.
    """
    contact, error = await _resolve_contact(contact_id)
    if error is not None:
        return error
    await contact.delete()
    return {"message": f"Contact {contact_id} deleted"}


@mcp.tool()
async def add_contact_point(
    contact_id: int,
    kind: str,
    value: str,
    label: str | None = None,
    primary: bool = False,
) -> dict:
    """Add one way to reach an existing contact: a phone number, email, and so on.

    Args:
        contact_id: The contact this belongs to.
        kind: One of mobile, phone, fax, email, im, website, address, other.
        value: The value itself -- the number, the address, the URL.
        label: Optional qualifier, e.g. "work" or "home".
        primary: Make this the primary point of its kind, demoting the previous
            one. Scoped to this kind only, so setting a primary mobile number
            leaves the primary email address alone.

    Returns:
        The created contact point, or an error message if the contact does not
        exist or belongs to another user.
    """
    contact, error = await _resolve_contact(contact_id)
    if error is not None:
        return error

    point = ContactPoint(contact_id=contact.id, kind=kind, value=value, label=label)
    await point.save()
    if primary:
        await point.make_primary()
    return _point_to_dict(point)


@mcp.tool()
async def update_contact_point(
    point_id: int,
    value: str | None = None,
    label: str | None = None,
    kind: str | None = None,
    primary: bool | None = None,
) -> dict:
    """Update one of the authenticated user's contact points. Only provided fields change.

    Args:
        point_id: The numeric ID of the contact point to update.
        value: New value.
        label: New label.
        kind: New kind, one of mobile, phone, fax, email, im, website, address,
            other. Changing the kind may leave two points of the same kind where
            one primary is expected; pass primary to re-establish it.
        primary: True to make this the primary point of its kind, False to
            demote it, None to leave it alone.

    Returns:
        The updated contact point, or an error message if it does not exist or
        belongs to another user.
    """
    point, error = await _resolve_point(point_id)
    if error is not None:
        return error
    if value is not None:
        point.value = value
    if label is not None:
        point.label = label
    if kind is not None:
        point.kind = kind
    await point.save()
    if primary is True:
        await point.make_primary()
    elif primary is False and point.is_primary:
        point.is_primary = False
        await point.save()
    return _point_to_dict(point)


@mcp.tool()
async def delete_contact_point(point_id: int) -> dict:
    """Delete one of the authenticated user's contact points.

    This removes the row outright rather than marking it: a contact point is a
    child of its contact and carries no meaning on its own. Deleting the contact
    itself is soft, so use delete_contact when the whole record should go.

    Args:
        point_id: The numeric ID of the contact point to delete.

    Returns:
        Confirmation message or error.
    """
    point, error = await _resolve_point(point_id)
    if error is not None:
        return error
    await point.delete()
    return {"message": f"Contact point {point_id} deleted"}


@mcp.tool()
async def import_vcard(vcard: str) -> dict:
    """Import one or more RFC 6350 vCard 4.0 cards into the address book.

    Each card becomes one contact owned by the authenticated user, with its
    TEL / EMAIL / IMPP / URL / ADR properties as contact points, its CATEGORIES
    as tags, and its ORG / TITLE / BDAY / NOTE mapped onto the matching fields.
    The whole batch is one transaction: either every card is imported or none
    is.

    Args:
        vcard: The vCard text. May contain several BEGIN:VCARD ... END:VCARD
            objects, folded lines and escaped text, as a .vcf file would.

    Returns:
        Dictionary with "imported" (one entry per card: contact id, point ids,
        UID and REV when the card carried them, and possible_duplicates) and
        "total". A malformed card returns an error message instead.
    """
    try:
        results = await VCardService.import_cards(vcard)
    except VCardError as exc:
        return {"error": str(exc)}
    return {
        "imported": [result.model_dump(mode="json") for result in results],
        "total": len(results),
    }


@mcp.tool()
async def export_vcard(contact_id: int) -> dict:
    """Export one of the authenticated user's contacts as vCard 4.0 text.

    The card carries FN, ORG, TITLE, BDAY, CATEGORIES, NOTE, a UID derived from
    the contact id (stable across exports) and a REV from the last update, plus
    one property per contact point with its TYPE parameters.

    Args:
        contact_id: The numeric ID of the contact.

    Returns:
        Dictionary with contact_id, uid and vcard, or an error message if the
        contact does not exist or belongs to another user.
    """
    try:
        result = await VCardService.export_card(contact_id)
    except VCardError as exc:
        return {"error": str(exc)}
    return result.model_dump(mode="json")


# 鈹€鈹€ Server entry point 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


def build_asgi_app(assembly: _Assembly | None = None):
    """Build the ASGI application.

    Exposed as a module-level factory so uvicorn's multiprocess supervisor can
    re-import it in each worker: with more than one worker, ``uvicorn.run``
    requires an import string rather than a live object, and each worker gets
    its own event loop and its own connection pool.

    The pool is created in the lifespan, not here, because that runs inside the
    worker's event loop.

    ``assembly`` defaults to the process's own; passing one is how a test
    exercises a deployment shape (a console identity with a fake JWKS) without
    rewriting the environment of a process that has already been assembled.
    """
    return (assembly or ASSEMBLY).app()


def run_server() -> None:
    """Serve over Streamable HTTP.

    One worker pins the service to a single core and a single event loop, which
    is the throughput ceiling long before the database becomes one.  Workers
    scale that out; each one opens its own pool, so the connection count the
    server needs is ``workers * pool_max``.
    """
    server_config = get_server_config()
    workers = get_worker_count()

    import uvicorn

    if workers > 1:
        # Multiprocess mode re-imports the target per worker, so it has to be an
        # import string; a live app object cannot be shared across processes.
        uvicorn.run(
            f"{__name__}:build_asgi_app",
            factory=True,
            host=server_config.bind_host,
            port=server_config.bind_port,
            workers=workers,
            log_level=get_uvicorn_log_level(),
        )
    else:
        uvicorn.run(
            build_asgi_app(),
            host=server_config.bind_host,
            port=server_config.bind_port,
        )


def main() -> None:
    configure_logging()
    try:
        run_server()
    except Exception as exc:
        print(f"contact-manager-mcp failed to start: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
