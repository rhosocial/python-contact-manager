"""MCP server exposing address book tools over Streamable HTTP.

Identity arrives as a bearer token in the ``Authorization`` header.  The SDK's
``AuthContextMiddleware`` verifies it before any tool runs and publishes the
result on a request-scoped ContextVar, so tools never see a token and never
take an identity argument — ``Contact``'s query class reads the verified
subject through :func:`contact_manager.identity.current_user_id`.

No MCP tool may enumerate across users.  ``User`` and ``ApiToken`` are not
user-scoped models (management code needs cross-user reads), so exposing them
as tools would be a full user dump.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date
from typing import Any, AsyncIterator, Optional

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.context import ServerMiddleware
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .auth import (
    TOOL_SCOPES,
    clear_resolved,
    parse_bearer,
    publish_resolved,
)
from .config import ServerConfig, configure_logging, get_server_config
from .credentials import SdkTokenVerifier
from .db import close_pool, connection, create_pool
from .errors import ContactManagerError
from .identity import current_user_id
from .manifest import AgentAppManifest
from .models import SCOPES, Contact, ContactPoint, User
from .schema import create_all
from .vcard import VCardError, VCardService

MCP_PATH = "/mcp"
PRM_PATH = "/.well-known/oauth-protected-resource"
MANIFEST_PATH = AgentAppManifest.PATH
LIVE_PATH = "/livez"
READY_PATH = "/readyz"
#: Kept as an alias of :data:`READY_PATH`: existing deployments and clients
#: already probe it, and it asks the same question (can this instance serve?).
HEALTH_PATH = "/healthz"

#: JSON-RPC call bodies are a few hundred bytes.  The SDK caps the request body
#: at 4 MiB, but this middleware drains it *before* that middleware runs, so the
#: cap has to be re-imposed here or an unauthenticated caller can make the
#: process buffer an arbitrary amount.
MAX_BODY_BYTES = 64 * 1024

#: How much of an already-refused body is read before the connection is dropped
#: regardless.  Matches the SDK's own 4 MiB cap, so a client that is within the
#: limit the SDK would have accepted always fits here.
DRAIN_CEILING_BYTES = 4 * 1024 * 1024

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
    either, because the wrapper is built by ``build_asgi_app`` and the server by
    ``build_server``, and neither holds a reference to the other.
    """

    __slots__ = ("pool",)

    def __init__(self) -> None:
        self.pool: Any = None


STATE = _ProcessState()


def auto_migrate() -> bool:
    """Whether to ensure the schema on boot. Off means "run setup-db first"."""
    return os.environ.get("CONTACT_AUTO_MIGRATE", "1") != "0"


def worker_count() -> int:
    """Uvicorn worker processes. One worker is a single event loop on one core."""
    try:
        workers = int(os.environ.get("CONTACT_WORKERS", "1"))
    except ValueError:
        workers = 1
    return max(1, workers)


@asynccontextmanager
async def lifespan(server: MCPServer) -> AsyncIterator[dict]:
    configure_logging()
    STATE.pool = await create_pool()
    try:
        if not auto_migrate():
            # Several instances booting at once would otherwise all issue
            # CREATE TABLE IF NOT EXISTS and contend on the same locks. Schema
            # changes belong in `contact-manager-setup-db` as a deploy step.
            log.info("skipping schema check (CONTACT_AUTO_MIGRATE is off)")
        else:
            async with connection(STATE.pool) as backend:
                await create_all(backend)
        yield {}
    finally:
        await close_pool(STATE.pool)


class _ScopeEnforcement:
    """Per-tool scope enforcement, producing an HTTP 403 before dispatch.

    The SDK's ``RequireAuthMiddleware`` demands *every* scope in
    ``AuthSettings.required_scopes``, which makes scopes all-or-nothing: a
    read-only token would be refused even from ``list_contacts``.  So the global
    requirement is left empty and the check is done per operation here, which is
    also what the spec asks for — the challenge then names the scope actually
    missing.

    This wraps the app at the ASGI level because an HTTP status is only available
    there; a ``ServerMiddleware`` would raise inside dispatch and the client
    would see a JSON-RPC error under a 200.  The trade-off is that it runs
    outside the SDK's own middleware, so a request with a forged ``Host`` is
    answered with 403/401 rather than 421.  Nothing is disclosed that the caller
    did not already hold — they presented the token themselves.

    A token that does not resolve is passed through untouched, leaving the 401 to
    the SDK so the two paths cannot drift.

    The same wrapper answers the unauthenticated GETs that have to exist
    outside the SDK's own paths: the OAuth protected-resource metadata
    (:data:`PRM_PATH`), the application manifest (:data:`MANIFEST_PATH`) and
    the health probes (:data:`LIVE_PATH`, :data:`READY_PATH`,
    :data:`HEALTH_PATH`).
    """

    def __init__(self, app, server: ServerConfig) -> None:
        self.app = app
        self.server = server
        self.resource_url = server.public_url.rstrip("/")
        # Built once: the document changes only when the process's settings do.
        self.manifest = AgentAppManifest(server).build()

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if scope.get("method") == "GET":
            if path.startswith(PRM_PATH):
                await self._send_prm(send)
                return
            if path == MANIFEST_PATH:
                await self._send_manifest(send)
                return
            if path == LIVE_PATH:
                await self._send_liveness(send)
                return
            if path in (READY_PATH, HEALTH_PATH):
                await self._send_readiness(STATE.pool, send)
                return

        # The pool is created in the lifespan, which runs after this wrapper is
        # built, so it is read per request rather than captured.
        pool = STATE.pool
        if scope.get("method") != "POST" or path != MCP_PATH or pool is None:
            await self.app(scope, receive, send)
            return

        try:
            body, messages = await _drain(receive, MAX_BODY_BYTES)
        except _BodyTooLarge as too_large:
            await self._drain_refusal(receive, too_large)
            await self._send_too_large(send)
            return
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            payload = None

        reset = None
        # The connection is held across the downstream call, not just across the
        # lookup below.  ``pool.connection()`` reuses an already-open context, so
        # _PooledConnectionMiddleware (which every request needs anyway) picks this
        # one up instead of borrowing a second.  That second borrow was costing a
        # full ``SELECT 1`` liveness probe — a whole extra round trip on a
        # remote database — for a connection the request was going to take anyway.
        async with AsyncExitStack() as stack:
            if required := self._required_scope(payload):
                header = _header(scope, "authorization")
                token = parse_bearer(header)
                if not token:
                    # No credential at all: let the SDK answer 401.
                    await self.app(scope, _replay(messages, receive), send)
                    return

                await stack.enter_async_context(connection(pool))
                record = None
                try:
                    record = await User.resolve_token(token)
                    # ARRAY_AGG over zero rows is NULL, not an empty list.
                    granted = tuple(record.scope_list or ())
                except ContactManagerError:
                    # Present but unusable — unknown, revoked, expired, or the
                    # account is closed.  Delegating keeps every invalid-credential
                    # response in the SDK's hands; answering 403 here would both
                    # misreport the cause and bypass its 401 challenge.
                    record = None
                except Exception as exc:  # noqa: BLE001
                    # The lookup could not be completed at all — no backend
                    # configured, the database is unreachable, the pool is
                    # exhausted.  Letting that escape turns every request into a
                    # 500 escaping this wrapper, which is not an answer this
                    # layer is allowed to give: the documented outcomes here are
                    # 401, 403, 413 and pass-through.
                    #
                    # The gate's only job is to *stop* a request it can prove is
                    # under-scoped.  Failing to resolve proves nothing, so it
                    # defers, and the SDK performs its own lookup and produces
                    # the real diagnosis.  That also keeps a database outage
                    # from being reported as an authentication problem.
                    log.warning("scope check could not resolve the token: %s", exc)
                    record = None

                if record is not None:
                    if required not in granted:
                        await self._send_scope_error(send, required)
                        return

                    # The SDK is about to ask the verifier about this same token.
                    # Hand over what we just resolved so it does not look it up
                    # again.  Only successes are published: a failure must still
                    # be answered by the SDK, and the memo must never outlive this
                    # request.
                    reset = publish_resolved(token, record)

            try:
                await self.app(scope, _replay(messages, receive), send)
            finally:
                if reset is not None:
                    clear_resolved(reset)

    async def _drain_refusal(self, receive, too_large: "_BodyTooLarge") -> None:
        """Read out a body that was refused for being too large.

        Skipped entirely when the body had already arrived in full: there is
        nothing left to read, and asking anyway would block on a message the
        client has no reason to send.
        """
        if not too_large.more:
            return
        try:
            await _discard(receive, DRAIN_CEILING_BYTES)
        except Exception as exc:
            # The peer went away mid-upload.  Answering is then pointless but
            # harmless, and letting it escape would turn a refused request into a
            # 500 that says nothing about why.
            log.debug("client disconnected while discarding an oversized body: %s", exc)

    @staticmethod
    def _required_scope(payload) -> Optional[str]:
        """Which scope this call needs, or ``None`` to defer to the SDK.

        The whole envelope is caller-controlled, so nothing here is trusted to
        have the expected shape: a malformed body has to fall through to the SDK
        for a clean 400 rather than raising inside the authentication path.
        """
        if not isinstance(payload, dict) or payload.get("method") != "tools/call":
            return None
        params = payload.get("params")
        if not isinstance(params, dict):
            return None
        name = params.get("name")
        if not isinstance(name, str):
            return None
        return TOOL_SCOPES.get(name)

    async def _send_prm(self, send) -> None:
        """Serve RFC 9728 metadata with the full scope list.

        The SDK derives ``scopes_supported`` from ``required_scopes``, which is
        empty here, so the document is built locally instead of advertising
        nothing.
        """
        await _send_json(
            send,
            200,
            {
                "resource": self.resource_url,
                "authorization_servers": [self.resource_url],
                "scopes_supported": list(SCOPES),
                "bearer_methods_supported": ["header"],
            },
        )

    async def _send_too_large(self, send) -> None:
        await _send_json(send, 413, {"error": "payload_too_large"})

    async def _send_scope_error(self, send, required: str) -> None:
        challenge = ", ".join(
            [
                'error="insufficient_scope"',
                f'error_description="Required scope: {required}"',
                f'scope="{required}"',
                f'resource_metadata="{self.resource_url}{PRM_PATH}"',
            ]
        )
        await _send_json(
            send,
            403,
            {
                "error": "insufficient_scope",
                "error_description": f"Required scope: {required}",
            },
            extra_headers=[(b"www-authenticate", f"Bearer {challenge}".encode())],
        )

    async def _send_manifest(self, send) -> None:
        """Serve the application manifest the management plane reads.

        Unauthenticated by design: it names the app and its permissions, never
        a credential.  The document was validated when it was built, so a
        malformed one cannot reach here.
        """
        await _send_json(send, 200, self.manifest.document())

    async def _send_liveness(self, send) -> None:
        """Answer ``/livez``: the process is up and its event loop responds.

        Deliberately zero I/O -- no pool, no database, no clock.  A liveness
        failure means "restart me", so it must not be caused by a dependency
        that a restart cannot fix.
        """
        await _send_json(send, 200, {"status": "ok"})

    async def _send_readiness(self, pool, send) -> None:
        """Report whether this process can actually serve (``/readyz``).

        ``pool is None`` means the lifespan has not run, which is the normal
        answer while the process is still starting.  Once there is a pool, the
        database is probed with ``ping`` (``SELECT 1``): a readiness check that
        never touches the database reports a container that is running but
        unable to answer a single tool call.

        The probe borrows from the same pool the tool calls use, so a saturated
        pool delays it — there is no reserved spare connection, because an idle
        one is exactly what ``CONTACT_POOL_MAX`` exists to bound.  Any
        exception is swallowed: a probe that raised would surface as a 500 from
        uvicorn rather than the 503 a load balancer needs to see.
        """
        healthy = False
        if pool is not None:
            try:
                async with connection(pool) as backend:
                    healthy = bool(await backend.ping())
            except Exception as exc:
                log.warning("readiness check failed: %s", exc)
        await _send_json(
            send, 200 if healthy else 503, {"status": "ok" if healthy else "unavailable"}
        )


async def _send_json(
    send, status: int, payload: dict, extra_headers: Optional[list] = None
) -> None:
    """Emit one complete JSON response.

    These four answers are produced here rather than by the SDK because they
    have to happen before dispatch: a status code is only available at the ASGI
    layer, and the SDK's own error paths would answer 200 with a JSON-RPC error
    body, which is not what a health check or a challenge consumer reads.
    """
    raw = json.dumps(payload).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode()),
                *(extra_headers or ()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": raw})


class _BodyTooLarge(Exception):
    """Raised when the request body exceeds :data:`MAX_BODY_BYTES`.

    ``more`` records whether the body was still incomplete when the limit was
    passed.  It is the difference between "there is more to read" and "the whole
    body has already arrived", and asking for a message that will never come
    blocks until the client gives up.
    """

    def __init__(self, more: bool) -> None:
        super().__init__("request body too large")
        self.more = more


async def _drain(receive, limit: int) -> tuple[bytes, list]:
    """Read the whole request body, keeping the messages for replay.

    Aborts as soon as the limit is passed rather than after buffering
    everything, so the memory is bounded no matter what the caller sends.
    """
    body = b""
    messages = []
    more = True
    while more:
        message = await receive()
        messages.append(message)
        body += message.get("body", b"")
        more = bool(message.get("more_body", False))
        if len(body) > limit:
            raise _BodyTooLarge(more)
    return body, messages


async def _discard(receive, ceiling: int) -> bool:
    """Read and throw away the rest of a request body that was already refused.

    Returns ``True`` when the body was read to its end, ``False`` when it passed
    ``ceiling`` and the connection is being dropped mid-upload.

    Reading it is not politeness, it is what makes the 413 arrive at all.  A
    server that answers while the peer is still uploading has to close the
    connection, and closing a socket that still holds unread bytes in its receive
    buffer is an RST, not a FIN — the client keeps the status line it had already
    parsed and loses the body, surfacing as ``IncompleteRead`` under any client
    that sent ``Connection: close``.  With a keep-alive connection it happens to
    work, which is why this survives casual testing.

    Nothing is accumulated: each chunk is counted and dropped, so the ceiling
    bounds the work rather than the memory.
    """
    read = 0
    more = True
    while more:
        message = await receive()
        read += len(message.get("body", b""))
        more = message.get("more_body", False)
        if read > ceiling:
            return False
    return True


def _replay(messages: list, receive):
    """Hand the buffered body back, then defer to the original ``receive``.

    Delegating matters: once the body is consumed the downstream app keeps
    calling ``receive()`` to watch for a disconnect.  Synthesising
    ``http.disconnect`` at that point makes the server tear the request down
    mid-response.
    """
    queue = list(messages)

    async def replay():
        if queue:
            return queue.pop(0)
        return await receive()

    return replay


def _header(scope: dict, name: str) -> Optional[str]:
    """Read a request header.

    ASGI header names arrive as bytes, so the lookup key is encoded before the
    comparison; passing the plain name here used to silently match nothing, which
    read as "no token" and therefore as "no scope check".
    """
    wanted = name.lower().encode()
    for key, value in scope.get("headers", ()):
        if key.lower() == wanted:
            return value.decode("latin-1")
    return None


class _PooledConnectionMiddleware(ServerMiddleware):
    """Gives every inbound request its own pooled connection.

    A public server handles requests concurrently, so the connection has to be
    scoped to the request rather than to the process: one process-wide
    connection would interleave concurrent tool calls and their transactions.
    Inside this, every model resolves to the same backend for that request.
    """

    async def __call__(self, ctx, call_next):
        if STATE.pool is None:
            return await call_next(ctx)
        async with connection(STATE.pool):
            return await call_next(ctx)



def build_server() -> MCPServer:
    """Construct the server with authentication wired in."""
    server_config = get_server_config()
    return MCPServer(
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
        lifespan=lifespan,
        middleware=[_PooledConnectionMiddleware()],
        token_verifier=SdkTokenVerifier(
            # The SDK verifies from its own authentication layer, outside the
            # request middleware, so the verifier needs the pool and a way into
            # a connection scope.  Injected rather than imported: this module
            # imports `credentials`, so importing back would be a cycle.
            pool=lambda: STATE.pool,
            connection=connection,
        ),
        auth=AuthSettings(
            issuer_url=server_config.public_url,
            resource_server_url=server_config.public_url,
            # Declared explicitly rather than left to default in 3.0.  This
            # service has no external identity provider: a bearer token is
            # opaque and resolves only if its SHA-256 digest is a row in
            # cm_api_tokens, so `User.resolve_token` is the whole check and
            # there is no separate audience for the SDK to compare against.
            # That is also why a token from another service sharing this
            # database cannot work here — it is not in this table at all.
            validate_token_resource=False,
            # Left empty on purpose: the SDK enforces these globally, which would
            # make every scope all-or-nothing.  _ScopeEnforcement checks per
            # tool instead, so a read-only token can still read.
            required_scopes=[],
        ),
    )


mcp = build_server()


def _parse_date(raw: str) -> date:
    """Parse an ISO 8601 date, raising ``ValueError`` on anything else.

    A tool raising is how the SDK reports bad input to the model, which is the
    right place for it — the alternative is returning ``{"error": ...}``, which
    reads like a missing row rather than a malformed argument.
    """
    return date.fromisoformat(raw.strip())


# ── Serialisation ────────────────────────────────────────────────────────────


def _point_to_dict(p: ContactPoint) -> dict:
    return {
        "id": p.id,
        "kind": p.kind,
        "value": p.value,
        "label": p.label,
        "is_primary": p.is_primary,
    }


def _group_points(points: Optional[list]) -> dict:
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


def _contact_to_dict(c, points: Optional[list] = None) -> dict:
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


async def _resolve_contact(contact_id: int) -> tuple[Optional[Contact], Optional[dict]]:
    """Load one of the caller's contacts, or an error payload.

    Every path that takes a contact id goes through here.  ``Contact.find_one``
    is user-scoped, so another user's id reads as not-found rather than
    forbidden — no probing for which ids exist.
    """
    contact = await Contact.find_one(contact_id)
    if contact is None:
        return None, {"error": f"Contact {contact_id} not found"}
    return contact, None


async def _resolve_point(point_id: int) -> tuple[Optional[ContactPoint], Optional[dict]]:
    """Load one of the caller's contact points, or an error payload."""
    point = await ContactPoint.find_one(point_id)
    if point is None:
        return None, {"error": f"Contact point {point_id} not found"}
    return point, None


# ── Tools ────────────────────────────────────────────────────────────────────


@mcp.tool()
async def whoami() -> dict:
    """Report which user this session is acting as, and what the token may do.

    Returns the authenticated user's id and username together with the scopes
    granted to the presented token. Useful for confirming the session is
    operating on the right account.
    """
    token = get_access_token()
    user = await User.find_one(current_user_id())
    return {
        "user_id": user.id,
        "username": user.username,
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
    company: Optional[str] = None,
    tag: Optional[str] = None,
    favorite: Optional[bool] = None,
    keyword: Optional[str] = None,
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
    张三), the pinyin initials, the company, the note, and every contact point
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
    company: Optional[str] = None,
    title: Optional[str] = None,
    department: Optional[str] = None,
    birthday: Optional[str] = None,
    note: Optional[str] = None,
    is_favorite: bool = False,
    tags: Optional[list] = None,
    mobile: Optional[str] = None,
    email: Optional[str] = None,
    wechat: Optional[str] = None,
    address: Optional[str] = None,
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
            # caller — there is no caller-supplied id on this path at all.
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
    name: Optional[str] = None,
    company: Optional[str] = None,
    title: Optional[str] = None,
    department: Optional[str] = None,
    birthday: Optional[str] = None,
    note: Optional[str] = None,
    is_favorite: Optional[bool] = None,
    tags: Optional[list] = None,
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
    label: Optional[str] = None,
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
    value: Optional[str] = None,
    label: Optional[str] = None,
    kind: Optional[str] = None,
    primary: Optional[bool] = None,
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


# ── Server entry point ───────────────────────────────────────────────────────


def build_asgi_app():
    """Build the ASGI application.

    Exposed as a module-level factory so uvicorn's multiprocess supervisor can
    re-import it in each worker: with more than one worker, ``uvicorn.run``
    requires an import string rather than a live object, and each worker gets
    its own event loop and its own connection pool.

    The pool is created in the lifespan, not here, because that runs inside the
    worker's event loop.
    """
    server_config = get_server_config()
    inner = mcp.streamable_http_app(
        stateless_http=True,
        host=server_config.bind_host,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=server_config.effective_allowed_hosts(),
            allowed_origins=server_config.effective_allowed_origins(),
        ),
    )
    return _ScopeEnforcement(inner, server_config)


def run_server() -> None:
    """Serve over Streamable HTTP.

    DNS-rebinding protection is only switched on automatically for a loopback
    bind host (``mcpserver/server.py:1144-1150``), so on a real hostname it has
    to be passed explicitly or the endpoint is left unprotected.

    One worker pins the service to a single core and a single event loop, which
    is the throughput ceiling long before the database becomes one.  Workers
    scale that out; each one opens its own pool, so the connection count the
    server needs is ``workers * pool_max``.
    """
    server_config = get_server_config()
    workers = worker_count()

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
            log_level=os.environ.get("CONTACT_UVICORN_LOG_LEVEL", "warning"),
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
