# src/contact_manager/routing.py
"""Dispatch browser paths to the web app and everything else to MCP.

The MCP app owns the lifespan that starts the SDK's session manager and the
process's connection pool, and a Starlette mount does not run a child's
lifespan.  This wrapper forwards lifespan messages to the MCP app untouched and
chooses between the two applications by path.  It is shared by both identity
modes so neither has its own copy of the dispatch rule.
"""

from __future__ import annotations

from typing import Any

__all__ = ["WebAndMcp"]


class WebAndMcp:
    """Route browser paths to the web app; everything else to the MCP transport."""

    __slots__ = ("_mcp", "_paths", "_prefixes", "_web")

    def __init__(
        self,
        web: Any,
        mcp: Any,
        *,
        paths: tuple[str, ...] = ("/",),
        prefixes: tuple[str, ...] = ("/auth/", "/static/", "/locale"),
    ) -> None:
        self._web = web
        self._mcp = mcp
        self._paths = paths
        self._prefixes = prefixes

    def _is_web(self, path: str) -> bool:
        return path in self._paths or any(path.startswith(p) for p in self._prefixes)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "lifespan":
            await self._mcp(scope, receive, send)
            return
        if scope.get("type") == "http" and self._is_web(scope.get("path", "")):
            scope["app"] = self._web
            await self._web(scope, receive, send)
            return
        await self._mcp(scope, receive, send)
