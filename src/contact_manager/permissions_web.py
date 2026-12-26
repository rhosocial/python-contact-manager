# src/contact_manager/permissions_web.py
"""The browser management surface that hosts ``/admin/permissions``.

This is a read-only projection: the page renders from
:class:`~contact_manager.permissions.DeclarationCatalogue`, performs no database
query of its own, holds no secret, and never calls the console or the issuer.
Access is decided by the injected ``authenticate`` callable, so the same page
works behind the local signed session and behind the console's verified
Keycloak browser cookie without a mode branch in the page itself.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from rhosocial.webui import WebUIAssets

from .permissions import (
    DEFAULT_LOCALE,
    PERMISSIONS_PATH,
    DeclarationCatalogue,
    LocalePolicy,
    PermissionCatalogue,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static" / "permissions"

Authenticate = Callable[[Request], Awaitable[bool]]


class PermissionsWebSurface:
    """One mounted management surface: declaration page, language switcher, CSS."""

    PATH = PERMISSIONS_PATH
    LOCALE_PATH = "/locale"
    WEB_PATHS = (PATH, LOCALE_PATH)
    WEB_PREFIXES = (f"{PATH}/", "/static/")

    __slots__ = (
        "_authenticate",
        "_catalogue",
        "_environment",
        "_locale_cookie",
        "_locale_samesite",
        "_locale_secure",
        "_sign_in_url",
        "_translations",
    )

    def __init__(
        self,
        *,
        catalogue: DeclarationCatalogue,
        translations: PermissionCatalogue,
        locale_cookie: str,
        locale_secure: bool,
        locale_samesite: str,
        authenticate: Authenticate,
        sign_in_url: str,
    ) -> None:
        self._catalogue = catalogue
        self._translations = translations
        self._locale_cookie = locale_cookie
        self._locale_secure = locale_secure
        self._locale_samesite = locale_samesite
        self._authenticate = authenticate
        self._sign_in_url = sign_in_url
        self._environment = Environment(
            loader=FileSystemLoader(str(TEMPLATES_DIR)),
            autoescape=select_autoescape(["html"]),
        )

    def locale_for(self, request: Request) -> str:
        """Negotiate one of the six languages for this browser."""
        return LocalePolicy.negotiate(
            request.cookies.get(self._locale_cookie),
            request.headers.get("accept-language"),
        )

    def render_page(
        self,
        locale: str,
        *,
        signed_in: bool = True,
        request: Any = None,
    ) -> str:
        """Render the real template with the real catalogue; no server required."""
        matched = LocalePolicy.match(locale) or DEFAULT_LOCALE
        gettext = self._translations.translations(matched).gettext
        data = self._catalogue.page_data()
        return self._environment.get_template("permissions.html").render(
            locale=matched,
            direction=LocalePolicy.direction(matched),
            title=gettext("Permissions"),
            gettext=gettext,
            request=request,
            signed_in=signed_in,
            sign_in_url=self._sign_in_url,
            application=data.application,
            rows=self._catalogue.rows(self._translations, matched) if signed_in else (),
            related=data.related,
            other_apps=data.other_apps,
        )

    def permissions_router(self) -> APIRouter:
        """The declaration route, mounted on the host's own web app."""
        router = APIRouter()

        @router.get(self.PATH, response_class=HTMLResponse)
        @router.get(f"{self.PATH}/", response_class=HTMLResponse)
        async def permissions(request: Request) -> HTMLResponse:
            locale = self.locale_for(request)
            if not await self._authenticate(request):
                return HTMLResponse(
                    self.render_page(locale, signed_in=False, request=request),
                    status_code=401,
                )
            return HTMLResponse(self.render_page(locale, request=request))

        return router

    def locale_router(self) -> APIRouter:
        """Remember an explicit language choice (used where the host has none)."""
        router = APIRouter()

        @router.get(self.LOCALE_PATH)
        async def switch_locale(lang: str = "", next: str = "/") -> RedirectResponse:
            matched = LocalePolicy.match(lang)
            if matched is None:
                return JSONResponse({"error": "unsupported_language"}, status_code=404)
            target = next if next.startswith("/") and not next.startswith("//") else "/"
            response = RedirectResponse(target, status_code=303)
            response.set_cookie(
                self._locale_cookie,
                matched,
                max_age=365 * 24 * 60 * 60,
                httponly=True,
                secure=self._locale_secure,
                samesite=self._locale_samesite,
                path="/",
            )
            return response

        return router

    def app(self) -> FastAPI:
        """The standalone console-mode surface: routes and its own shared CSS."""
        app = FastAPI(
            title="contact-manager permissions",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
        app.mount("/static/webui", StaticFiles(directory=WebUIAssets.static_directory()))
        app.mount("/static/permissions", StaticFiles(directory=STATIC_DIR))
        app.include_router(self.permissions_router())
        app.include_router(self.locale_router())
        return app


__all__ = ["STATIC_DIR", "TEMPLATES_DIR", "PermissionsWebSurface"]
