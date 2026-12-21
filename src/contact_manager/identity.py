"""Single exit point for the current identity.

Every read of "who is calling" goes through :func:`current_subject`.  It
resolves, in order:

1. ``_sdk_access_token()`` — the SDK's request-scoped ContextVar, populated by
   ``AuthContextMiddleware`` on every remote HTTP request after
   ``TokenVerifier.verify_token`` has already validated the bearer token.
2. ``_cli_user`` — a ContextVar the CLI sets once in ``_init()``, because the
   CLI has no HTTP request and therefore no SDK authentication layer.

Both paths re-resolve on every operation; the ContextVar only carries the
already-resolved subject for the duration of one call.  It is a per-invocation
hand-off, not session state.

This module deliberately imports no model, so that ``models`` may depend on it
without creating a cycle.
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar, Token
from functools import lru_cache

from .errors import Unauthenticated

_cli_subject: ContextVar[str | None] = ContextVar("contact_cli_subject", default=None)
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


def set_cli_subject(subject: str | int, token: str) -> Token:
    """Bind the canonical ``subject`` and the presented ``token`` for the CLI.

    The token is kept so that ``whoami`` can report the scopes actually granted
    to it, rather than the full vocabulary.  ``subject`` is normalised to a
    string: the identity system decides what it looks like.
    """
    _cli_token.set(token)
    return _cli_subject.set(str(subject))


def reset_cli_subject(token: Token) -> None:
    """Undo a previous :func:`set_cli_subject`."""
    _cli_subject.reset(token)


def current_cli_token() -> str | None:
    """Return the token this process authenticated with, if any."""
    return _cli_token.get()


def current_subject() -> str:
    """Return the caller's canonical subject, or raise :class:`Unauthenticated`.

    The string is whatever the deployment's identity system calls the user:
    the local user id in the bundled system, the OIDC ``sub`` in agentplane
    mode.  One deployment has exactly one identity system, so the value has one
    namespace and is never reinterpreted.
    """
    token = _sdk_access_token()
    if token is not None:
        return str(token.subject)
    subject = _cli_subject.get()
    if subject is None:
        raise Unauthenticated(
            "no verified identity in this context. Pass a token with "
            "--token / CONTACT_TOKEN, or send 'Authorization: Bearer <token>' "
            "on a remote MCP request."
        )
    return subject
