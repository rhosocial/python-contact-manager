# src/contact_manager/standalone.py
"""The standalone deployment's identity: a local account store, a browser
session and opaque MCP tokens.

Standalone means *this process is the identity provider*.  It owns no bespoke
user or token table — ``rhosocial.user`` does:

``users`` / ``user_infos``
    the account and its profile (``username``, ``status``);
``password_auths``
    scrypt password credentials, rotated in place;
``local_tokens``
    the SHA-256 digests of the opaque tokens MCP clients present.

Three objects come out of that one store and every surface shares them:

* :attr:`StandaloneIdentity.accounts` — the account-state source the session
  and token verifiers re-read on every request, so disabling an account or
  rotating a password takes effect immediately;
* :attr:`StandaloneIdentity.tokens` — the library's
  :class:`~rhosocial.user.identity.token.AsyncLocalTokenVerifier`, stamped with
  this deployment's RFC 8707 resource identifier;
* the :class:`~rhosocial.user.identity.web.LocalLoginSurface` — the shipped
  sign-in page, mounted on this process's own origin with a host-only cookie,
  whose own verifier is the session check (one instance, so the routes and the
  pages cannot drift).

The browser session and the MCP token are deliberately different credentials:
a cookie must never be usable as a bearer token, and a token must not be
accepted because a browser happens to be signed in.  What they share is the
account they resolve to, and therefore the text owner key written on every
contact row.

This module builds no local identity for a console deployment.  ``mcp_server``
imports it only on the ``local`` branch, so an ``agentplane`` process never
constructs a password check, a session codec or a login surface.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

__all__ = [
    "SessionState",
    "StandaloneIdentity",
    "TEMPLATES_DIR",
]

#: The Jinja shell this service supplies to the shipped login page.
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

#: Browser paths this process serves itself; everything else is the MCP app.
WEB_PATHS = ("/",)
WEB_PREFIXES = ("/auth/", "/static/", "/locale")


class SessionState(BaseModel):
    """What ``/auth/session`` reports about the caller's cookie.

    Typed on purpose: the endpoint projects this model and nothing else, so a
    field cannot appear in the response without existing here first.
    """

    signed_in: bool
    user_id: str | None = None
    username: str | None = None


class StandaloneIdentity:
    """The local identity stack, built once per process.

    :param resource: the RFC 8707 identifier of the MCP endpoint.  The library's
        token verifier stamps it on every principal, and agentplane's assembly
        compares it, so a token minted for another deployment cannot be replayed
        here.
    :param pool: returns the process's connection pool, or ``None`` before the
        lifespan has created it.  Injected rather than imported because
        ``mcp_server`` imports this module and owns the pool.
    :param connection: the scope opener (``db.request_scope``).  Also injected,
        for the same reason.
    """

    __slots__ = ("accounts", "tokens", "_pool", "_connection")

    def __init__(
        self,
        *,
        resource: str,
        pool: Callable[[], Any],
        connection: Callable[[Any], Any],
    ) -> None:
        from rhosocial.user.identity.profile import AsyncUserInfo
        from rhosocial.user.identity.session import AsyncUserAccountSource
        from rhosocial.user.identity.token import AsyncLocalTokenVerifier

        self._pool = pool
        self._connection = connection
        #: One account-state source for both verifiers: the session and the
        #: token must agree about whether an account may be used right now.
        self.accounts = AsyncUserAccountSource(status_model=AsyncUserInfo)
        self.tokens = AsyncLocalTokenVerifier(self.accounts, resource=resource)

    # -- the login surface --------------------------------------------------

    def login_surface(self, web: Any) -> Any:
        """Build the shipped sign-in router for this deployment's values.

        ``web`` is :class:`contact_manager.config.WebConfig`.  Imported here
        rather than at module scope so importing this module stays possible in
        a process that did not install the ``[web]`` extra — the MCP transport
        itself needs none of FastAPI.
        """
        from rhosocial.user.identity.web import (
            LocalLoginCookie,
            LocalLoginCsrf,
            LocalLoginLocale,
            LocalLoginSurface,
            LocalPasswordCheck,
            LocalProfileUsernameLookup,
        )

        return LocalLoginSurface(
            # The library's own seams: user_infos.username -> users, and
            # password_auths through a constant-time refusal for an unknown
            # name.  Named explicitly so the dependency is visible here.
            usernames=LocalProfileUsernameLookup(),
            passwords=LocalPasswordCheck(),
            accounts=self.accounts,
            secret=web.session_secret,
            cookie=LocalLoginCookie(
                name=web.session_cookie,
                secure=web.session_secure,
                samesite=web.session_samesite,
                path="/",
                max_age=web.session_ttl,
            ),
            csrf=LocalLoginCsrf(
                cookie_name=web.csrf_cookie,
                form_field=web.csrf_field,
                same_site=web.session_samesite,
                secure=web.session_secure,
            ),
            templates=str(TEMPLATES_DIR),
            base_template="base.html",
            locale=LocalLoginLocale(cookie_name=web.locale_cookie),
            logout_redirect="/",
        )

    # -- the composed application ------------------------------------------

    def app(self, mcp_app: Any, *, web: Any, resource: str) -> Any:
        """The ASGI application: browser routes, then the MCP transport.

        Not a ``Mount``: the MCP app owns the lifespan that starts the SDK's
        session manager and the pool, and a Starlette mount does not run a
        child's lifespan.  So :class:`_WebAndMcp` forwards lifespan messages to
        the MCP app untouched and chooses between the two by path.  Anything
        this process does not claim — ``/mcp``, the RFC 9728 well-known paths,
        probes — therefore reaches the same agentplane assembly a console
        deployment serves.
        """
        from fastapi import FastAPI, Request

        surface = self.login_surface(web)
        app = FastAPI(
            title="contact-manager",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
        # The shared design system first: "/static" would otherwise swallow
        # "/static/webui" (Starlette matches mounts in registration order).
        surface.mount_assets(app)

        @app.middleware("http")
        async def pooled(request, call_next):
            """Give every page request its own pooled connection.

            The login surface's seams query the account store outside the MCP
            transport, so the scope has to be opened here; a static asset does
            not query anything and does not take a connection.
            """
            if request.url.path.startswith("/static/"):
                return await call_next(request)
            pool = self._pool()
            if pool is None:
                return await call_next(request)
            async with self._connection(pool):
                return await call_next(request)

        async def _state(cookie: str) -> SessionState:
            """Verify the session cookie and read the account it names."""
            session = await surface.verifier.verify(cookie)
            if session is None:
                return SessionState(signed_in=False)
            info = await self.accounts.load(session.subject)
            if info is None:
                return SessionState(signed_in=False)
            profile = _user_info_model()
            rows = await (
                profile.query().where(profile.c.user_id == info.user_id).all()
            )
            username = rows[0].username if rows else None
            return SessionState(
                signed_in=True, user_id=session.subject, username=username
            )

        @app.get("/")
        async def home(request: Request):
            """The page a signed-in browser lands on, and a service card.

            No dashboard: this service's product is the MCP endpoint.  The page
            reports whether the cookie is valid so a reader knows the sign-in
            took effect, and points at the endpoint a client should dial.
            """
            from fastapi.responses import JSONResponse

            state = await _state(request.cookies.get(web.session_cookie, ""))
            return JSONResponse(
                {
                    "service": "contact-manager",
                    "signed_in": state.signed_in,
                    "user_id": state.user_id,
                    "mcp": resource,
                    "login": surface.login_path,
                }
            )

        @app.get("/auth/session")
        async def session_state(request: Request):
            """JSON view of the browser session.

            The cookie is verified against the account row on every call — a
            signature alone says nothing about whether the account is still
            active — so this is also how a client can notice a revocation.
            """
            from fastapi.responses import JSONResponse

            state = await _state(request.cookies.get(web.session_cookie, ""))
            return JSONResponse(
                state.model_dump(exclude_none=True),
                status_code=200 if state.signed_in else 401,
            )

        @app.get("/locale")
        async def switch_locale(lang: str = "", next: str = "/"):
            """Remember an explicit language choice for this browser.

            The surface reads the cookie on the next render; writing it is the
            host's job, which is why this route lives here and not in the
            library.  Only a catalogue the surface ships is accepted.
            """
            from fastapi.responses import JSONResponse, RedirectResponse
            from rhosocial.user.identity.web import LocalLoginLocale

            matched = LocalLoginLocale.match(lang)
            if matched is None:
                return JSONResponse(
                    {"error": "unsupported_language"}, status_code=404
                )
            target = next if next.startswith("/") and not next.startswith("//") else "/"
            response = RedirectResponse(target, status_code=303)
            response.set_cookie(
                web.locale_cookie,
                matched,
                max_age=365 * 24 * 60 * 60,
                httponly=True,
                secure=web.session_secure,
                samesite=web.session_samesite,
                path="/",
            )
            return response

        # The library owns the form, its submission and the CSRF check; this
        # process supplies the shell, the cookie names and the secret.
        app.include_router(surface.router)
        return _WebAndMcp(app, mcp_app)


def _user_info_model() -> Any:
    """The library's profile model (imported lazily, once)."""
    from rhosocial.user.identity.profile import AsyncUserInfo

    return AsyncUserInfo


class _WebAndMcp:
    """Route browser paths to the web app; everything else to the MCP transport.

    ``lifespan`` is forwarded to the MCP app because that is where the SDK's
    session manager and this process's connection pool start.  An ``http``
    request the web app does not claim reaches the same assembly a console
    deployment serves, so the RFC 9728 document, the per-tool 403 and the body
    cap are one implementation in both modes.
    """

    __slots__ = ("_web", "_mcp")

    def __init__(self, web: Any, mcp: Any) -> None:
        self._web = web
        self._mcp = mcp

    def _is_web(self, path: str) -> bool:
        return path in WEB_PATHS or any(path.startswith(p) for p in WEB_PREFIXES)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "lifespan":
            await self._mcp(scope, receive, send)
            return
        if scope.get("type") == "http" and self._is_web(scope.get("path", "")):
            scope["app"] = self._web
            await self._web(scope, receive, send)
            return
        await self._mcp(scope, receive, send)
