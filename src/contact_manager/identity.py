"""Single exit point for the current identity.

Every read of "who is calling" goes through :func:`current_user_id`.  It
resolves, in order:

1. ``_sdk_access_token()`` — the SDK's request-scoped ContextVar, populated by
   ``AuthContextMiddleware`` on every remote HTTP request after
   ``TokenVerifier.verify_token`` has already validated the bearer token.
2. ``_cli_user`` — a ContextVar the CLI sets once in ``_init()``, because the
   CLI has no HTTP request and therefore no SDK authentication layer.

Both paths re-resolve on every operation; the ContextVar only carries the
already-resolved integer for the duration of one call.  It is a per-invocation
hand-off, not session state.

This module deliberately imports no model, so that ``models`` may depend on it
without creating a cycle.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from functools import lru_cache
from typing import Callable, Optional

from .errors import Unauthenticated

_cli_user: ContextVar[int | None] = ContextVar("contact_cli_user", default=None)
_cli_token: ContextVar[str | None] = ContextVar("contact_cli_token", default=None)

#: ``get_access_token`` is resolved on first use, not imported at module scope.
#:
#: It lives in ``mcp.server.auth.middleware.auth_context``, and importing that
#: pulls in the whole MCP SDK *including the client* — measured at 2.8 s of a
#: 4.9 s interpreter start.  The CLI never consults it: it binds its own
#: ContextVar below, and has no HTTP request and therefore no SDK
#: authentication layer.  Paying that on every ``contact-manager`` invocation,
#: and again for every ``test_cli.py`` subprocess, buys nothing.
#:
#: Cached rather than imported per call, because the function is on the hot path
#: of every query.
@lru_cache(maxsize=1)
def _access_token_lookup() -> Callable[[], object]:
    """The SDK's token reader, imported once.

    ``lru_cache`` rather than a module-level name: caching the *lookup* and
    calling it on every use means the value stays request-scoped, and a
    rebindable module global would need ``global`` to hold something that is
    set exactly once.

    Cached rather than imported per call because the import sits on the hot
    path of every query.
    """
    from mcp.server.auth.middleware.auth_context import get_access_token

    return get_access_token


def _sdk_access_token() -> object:
    """The SDK's request-scoped access token, or ``None`` outside a request."""
    return _access_token_lookup()()


def set_cli_user(user_id: int, token: str) -> Token:
    """Bind ``user_id`` and the presented ``token`` for the CLI process.

    The token is kept so that ``whoami`` can report the scopes actually granted
    to it, rather than the full vocabulary.
    """
    _cli_token.set(token)
    return _cli_user.set(user_id)


def reset_cli_user(token: Token) -> None:
    """Undo a previous :func:`set_cli_user`."""
    _cli_user.reset(token)


def current_cli_token() -> str | None:
    """Return the token this process authenticated with, if any."""
    return _cli_token.get()


def current_user_id() -> int:
    """Return the current user id, or raise :class:`Unauthenticated`."""
    token = _sdk_access_token()
    if token is not None:
        return int(token.subject)
    user_id = _cli_user.get()
    if user_id is None:
        raise Unauthenticated(
            "no verified identity in this context. Pass a token with "
            "--token / CONTACT_TOKEN, or send 'Authorization: Bearer <token>' "
            "on a remote MCP request."
        )
    return user_id
