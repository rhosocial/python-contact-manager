# src/contact_manager/credentials.py
"""Where the deployment's credentials come from — one place, one credential check.

Two modes, two sources, and neither is a second implementation of the other:

``agentplane`` (console)
    :class:`ConsoleCredentials` builds the framework's ``JwtTokenVerifier`` over
    an ``AsyncJwksCache`` for the issuer's published keys.  Signature, ``iss``,
    ``aud`` and expiry are checked locally; the request path never reaches the
    authorization server.

``local`` (standalone)
    The credential check is ``rhosocial.user.models.identity.token.AsyncLocalTokenVerifier``
    — the library's — and it is constructed by
    :class:`contact_manager.standalone.StandaloneIdentity`, not here.  This
    module only wraps it in :class:`ScopedVerifier`, which does two things and
    nothing else: open the process's connection scope around the lookup (the
    MCP assembly resolves credentials *outside* the request middleware), and
    project the library's principal onto the SDK's ``AccessToken`` through
    agentplane's own ``resolve_for_sdk``.

**The local wrapper resolves nothing.**  A wrapper that looked up token
digests itself would be the copy that eventually forgets ``revoked_at`` — a
full authentication bypass rather than a bug someone notices.  Everything
security-relevant stays in the library, which re-reads the account row on every
verification.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from rhosocial.agentplane.security.credentials import CredentialSource
from rhosocial.agentplane.security.verifier import resolve_for_sdk

from .config import IdentityConfig
from .errors import ConfigurationError

__all__ = ["ConsoleCredentials", "ScopedVerifier"]


class ScopedVerifier:
    """Present a database-backed credential source to the MCP SDK.

    The SDK's ``token_verifier`` slot needs ``verify_token``; the assembly's
    scope gate needs ``verify``.  Both land here, so one request resolves the
    credential once: the gate's answer is published in agentplane's
    request-scope memo, and the SDK's second question is answered from it.

    ``pool`` is a callable returning the process's pool (or ``None`` before the
    lifespan ran) and ``connection`` the scope opener.  They are injected
    because this module cannot import ``mcp_server`` without a cycle.
    """

    __slots__ = ("_connection", "_pool", "_source")

    def __init__(
        self,
        source: CredentialSource,
        *,
        pool: Callable[[], Any] | None = None,
        connection: Callable[[Any], Any] | None = None,
    ) -> None:
        self._source = source
        # Injected rather than imported, because importing ``mcp_server`` from
        # here would be a cycle: it imports this module to build its verifier.
        self._pool = pool or (lambda: None)
        self._connection = connection or _NullScope.open

    @property
    def source(self) -> CredentialSource:
        """The credential source this adapter presents to the SDK."""
        return self._source

    def metadata(self) -> dict[str, Any] | None:
        """Whatever the source has to advertise; ``None`` for a local table.

        ``None`` is what makes the RFC 9728 well-known path a 404: a standalone
        deployment has no authorization server to point a client at, and a
        document missing ``authorization_servers`` would send one to a host
        that cannot issue for it.
        """
        return self._source.metadata()

    async def verify(self, token: str) -> Any:
        """Resolve through the source, inside a connection scope when there is one.

        A model query without a backend has nowhere to run, and the assembly
        verifies *before* the request middleware opens a connection, so the
        scope is opened here.  Without a pool the resolution is still
        attempted: a caller that never wired one (a test, or a process whose
        lifespan has not run) gets whatever the source says, which is a real
        answer in the first case and ``None`` in the second.
        """
        pool = self._pool()
        if pool is None:
            return await self._source.verify(token)
        async with self._connection(pool):
            return await self._source.verify(token)

    async def verify_token(self, token: str) -> Any:
        """``None`` for "not a credential", which is what the SDK's 401 needs.

        The projection is agentplane's ``resolve_for_sdk``, which owns the memo
        and the ``AccessToken`` shape.  An exception escaping here would become
        an unhandled 500 on every request, and that function already logs the
        cause and answers ``None``.
        """
        return await resolve_for_sdk(self, token)


class _NullScope:
    """The default scope opener: there is no pool, so there is nothing to open."""

    @staticmethod
    @asynccontextmanager
    async def open(pool: Any = None):
        """Yield ``None``; a source without a pool needs no connection."""
        yield None


class ConsoleCredentials:
    """The console (``agentplane``) verifier over the issuer's published keys."""

    @staticmethod
    def build(identity: IdentityConfig) -> Any:
        """The verifier named by the deployment's identity block.

        ``local`` has no keys to fetch, so asking for one is a configuration
        mistake rather than something to answer with a token-table source.
        """
        if not identity.is_console:
            raise ConfigurationError(
                "a local identity verifies its own tokens against local_tokens; "
                "there is no JWKS cache to build"
            )
        endpoint = identity.jwks_endpoint()
        if endpoint is None:  # pragma: no cover - IdentityConfig guarantees one
            raise ValueError("an agentplane identity needs a JWKS endpoint")
        from rhosocial.agentplane.security import AsyncJwksCache

        return ConsoleCredentials.over(identity, AsyncJwksCache(endpoint))

    @staticmethod
    def over(identity: IdentityConfig, cache: Any) -> Any:
        """The console verifier over a given key cache.

        ``cache`` is a required argument, never defaulted: a deployment gets the
        cache :meth:`build` makes over its published endpoint, and a test injects
        a fake fetch.  There is no "build one for me" default, because that
        would put a second decision about where keys come from outside the
        configuration module.
        """
        if not identity.is_console:
            raise ConfigurationError(
                "a local identity verifies its own tokens against local_tokens; "
                "there is no JWKS cache to wrap"
            )
        from rhosocial.agentplane.security import JwtTokenVerifier

        return JwtTokenVerifier(
            cache,
            issuer=str(identity.issuer),
            resource=str(identity.resource),
            # The shared authorization server binds tokens to one audience per
            # application, not to the endpoint URL, so `aud` is checked exactly.
            audience=[identity.audience],
        )
