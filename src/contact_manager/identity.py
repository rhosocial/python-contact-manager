# src/contact_manager/identity.py
"""Single exit point for the current identity.

Every read of "who is calling" goes through :func:`current_user_id`.  It
resolves, in order:

1. ``_sdk_access_token()`` — the SDK's request-scoped ContextVar, populated by
   ``AuthContextMiddleware`` on every remote MCP request after the credential
   has already been verified.  The subject is the local user id (standalone) or
   the OIDC ``sub`` (console), always as text.
2. ``_cli_user`` — a ContextVar the CLI sets once it has verified a credential,
   because the CLI has no HTTP request and therefore no SDK authentication
   layer.

Both paths re-resolve on every operation; the ContextVar only carries the
already-resolved id for the duration of one call.  It is a per-invocation
hand-off, not session state.

**The id is an opaque text key in both identity modes.**  A standalone
deployment writes the local ``users.id`` *as text*; a console deployment writes
the token's ``sub``.  There is no projection table and no integer round trip, so
the ownership predicate has one shape and a mode change is a deployment change
rather than a schema change.

Nothing here imports a model or the library, so ``models`` may depend on it
without creating a cycle.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from functools import lru_cache
from typing import Callable

from .errors import Unauthenticated

_cli_user: ContextVar[str | None] = ContextVar("contact_cli_user", default=None)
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
    """
    from mcp.server.auth.middleware.auth_context import get_access_token

    return get_access_token


def _sdk_access_token() -> object:
    """The SDK's request-scoped access token, or ``None`` outside a request."""
    return _access_token_lookup()()


def set_cli_user(user_id: str | int, token: str) -> Token:
    """Bind ``user_id`` and the presented ``token`` for the CLI process.

    The token is kept so that ``whoami`` can report the scopes actually granted
    to it, rather than the full vocabulary.  ``user_id`` is coerced to text
    here, so the ContextVar cannot carry an integer into a text column.
    """
    _cli_token.set(token)
    return _cli_user.set(str(user_id))


def reset_cli_user(token: Token) -> None:
    """Undo a previous :func:`set_cli_user`."""
    _cli_user.reset(token)


def current_cli_token() -> str | None:
    """Return the token this process authenticated with, if any."""
    return _cli_token.get()


def current_user_id() -> str:
    """Return the current row-owner key, or raise :class:`Unauthenticated`.

    ``str`` in both modes: the SDK publishes the verified subject (console) or
    the local user id as text (standalone), and neither is parsed back into an
    integer.  A JSON number that happens to look like an id is still a string —
    the ownership predicate compares text with text.
    """
    token = _sdk_access_token()
    if token is not None:
        subject = getattr(token, "subject", None)
        if subject:
            return str(subject)
        raise Unauthenticated("the verified credential carries no subject")
    user_id = _cli_user.get()
    if user_id is None:
        raise Unauthenticated(
            "no verified identity in this context. Pass a token with "
            "--token / RHOSOCIAL_CONTACT_TOKEN, or send "
            "'Authorization: Bearer <token>' on a remote MCP request."
        )
    return user_id


__all__ = [
    "current_cli_token",
    "current_user_id",
    "reset_cli_user",
    "set_cli_user",
]
