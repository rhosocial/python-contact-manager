"""Per-tool scope enforcement, exercised over ASGI directly.

No database and no HTTP server: the application object is driven with a
synthetic scope, which is enough to see the status code and the challenge
headers.  What matters here is the *response*, not the tool: an insufficient
scope has to be an HTTP 403 with a ``WWW-Authenticate`` header, because that is
the only thing a client can act on.  A tool that raised would produce a
JSON-RPC error under a 200 and the client would report a protocol failure.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager, contextmanager

import pytest

from contact_manager.auth import TOOL_SCOPES
from contact_manager.manifest import AgentAppManifest, AppManifest
from contact_manager.mcp_server import (
    HEALTH_PATH,
    LIVE_PATH,
    MANIFEST_PATH,
    MCP_PATH,
    PRM_PATH,
    READY_PATH,
    build_asgi_app,
)

READ = "contact.contacts:read"
WRITE = "contact.contacts:write"

TOOLS = sorted(set(TOOL_SCOPES) | {"whoami"})


class _Capture:
    """Collects what an ASGI app sends."""

    def __init__(self) -> None:
        self.status = None
        self.headers: dict = {}
        self.body = b""

    async def __call__(self, message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    def json(self):
        return json.loads(self.body) if self.body else None


def _scope(method: str, path: str, body: bytes = b"", token: str | None = None):
    headers = [(b"host", b"127.0.0.1:8000"), (b"content-type", b"application/json")]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers,
        "query_string": b"",
    }


async def _post(payload: dict, token: str | None = None, app=None):
    capture = _Capture()
    raw = json.dumps(payload).encode()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    await (app or build_asgi_app())(_scope("POST", MCP_PATH, raw, token), receive, capture)
    return capture


def _tools_call(name: str, arguments: dict | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


# ── No credential ────────────────────────────────────────────────────────────


async def test_no_token_is_401_with_a_challenge():
    response = await _post(_tools_call("get_contact", {"contact_id": 1}))
    assert response.status == 401
    challenge = response.headers.get("www-authenticate", "")
    assert "Bearer" in challenge
    assert "resource_metadata" in challenge


async def test_unknown_token_is_401():
    response = await _post(_tools_call("get_contact", {"contact_id": 1}), token="cm_nope")
    assert response.status == 401


# ── Scope table ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_is_in_the_scope_table(tool):
    if tool == "whoami":
        assert tool not in TOOL_SCOPES
    else:
        assert TOOL_SCOPES[tool] in (READ, WRITE)


@pytest.mark.parametrize(
    "tool, expected",
    [
        ("get_contact", READ),
        ("get_contact_card", READ),
        ("list_contacts", READ),
        ("search_contacts", READ),
        ("create_contact", WRITE),
        ("update_contact", WRITE),
        ("delete_contact", WRITE),
        ("add_contact_point", WRITE),
        ("update_contact_point", WRITE),
        ("delete_contact_point", WRITE),
    ],
)
def test_tool_to_scope_mapping(tool, expected):
    assert TOOL_SCOPES[tool] == expected


# ── The gate itself ──────────────────────────────────────────────────────────


def test_required_scope_is_derived_from_the_envelope():
    """The gate reads the tool name out of the request body, so a name that is
    not in the table has to fall through to the SDK rather than raise."""
    from contact_manager.mcp_server import _ScopeEnforcement

    gate = _ScopeEnforcement.__new__(_ScopeEnforcement)
    assert gate._required_scope(None) is None
    assert gate._required_scope({}) is None
    assert gate._required_scope({"method": "tools/list"}) is None
    assert gate._required_scope({"method": "tools/call"}) is None
    assert gate._required_scope({"method": "tools/call", "params": {}}) is None
    assert gate._required_scope({"method": "tools/call", "params": {"name": 1}}) is None
    assert gate._required_scope(_tools_call("create_contact")) == WRITE
    assert gate._required_scope(_tools_call("whoami")) is None
    assert gate._required_scope(_tools_call("no_such_tool")) is None


def test_malformed_bodies_do_not_raise_inside_the_auth_path():
    """The envelope is entirely caller-controlled, so nothing about its shape can
    be assumed; a bad body has to reach the SDK for a clean 400."""
    from contact_manager.mcp_server import _ScopeEnforcement

    gate = _ScopeEnforcement.__new__(_ScopeEnforcement)
    for payload in ([], "text", 42, None, {"method": "tools/call", "params": []}):
        assert gate._required_scope(payload) is None


async def test_bearer_header_lookup_matches_bytes_keys():
    """Regression: ASGI header names arrive as bytes.

    Comparing against a plain ``str`` matches nothing, the token reads as absent,
    and the scope check is then silently skipped — a read-only token gets a 200
    from a write tool.  Nothing catches it in casual testing, because the
    credential is presented by the caller.
    """
    from contact_manager.mcp_server import _header

    scope = {"headers": [(b"authorization", b"Bearer cm_x"), (b"host", b"h")]}
    assert _header(scope, "authorization") == "Bearer cm_x"
    assert _header(scope, "Host") == "h"
    assert _header(scope, "missing") is None


def test_parse_bearer():
    from contact_manager.auth import parse_bearer

    assert parse_bearer("Bearer abc") == "abc"
    assert parse_bearer("bearer abc") == "abc"
    assert parse_bearer("Bearer   abc  ") == "abc"
    assert parse_bearer("Basic abc") is None
    assert parse_bearer("Bearer") is None
    assert parse_bearer("") is None
    assert parse_bearer(None) is None


def test_resolved_credential_is_handed_over_within_one_request():
    """The scope gate resolves the token, then the SDK asks about the same one.
    Without the hand-off that is two lookups per request; with it, one.

    Keyed on the exact credential, so a request presenting a different token
    can never pick up someone else's resolution.
    """
    from contact_manager.auth import clear_resolved, publish_resolved, take_resolved

    assert take_resolved("cm_a") is None
    reset = publish_resolved("cm_a", {"user_id": 1})
    try:
        assert take_resolved("cm_b") is None, "a different token must not match"
        assert take_resolved("cm_a") == {"user_id": 1}
        # Consumed: a second take falls through to a real lookup rather than
        # handing out a stale resolution.
        assert take_resolved("cm_a") is None
    finally:
        clear_resolved(reset)


# ── Unauthenticated endpoints ────────────────────────────────────────────────


async def test_protected_resource_metadata_lists_the_full_vocabulary():
    """The SDK derives ``scopes_supported`` from ``required_scopes``, which is
    empty here, so the document is built locally rather than advertising
    nothing."""
    capture = _Capture()

    async def receive():  # pragma: no cover - never called
        return {"type": "http.disconnect"}

    await build_asgi_app()(_scope("GET", PRM_PATH), receive, capture)
    assert capture.status == 200
    body = capture.json()
    assert sorted(body["scopes_supported"]) == sorted([READ, WRITE])
    assert body["bearer_methods_supported"] == ["header"]


async def _get(path: str):
    """Drive one unauthenticated GET through the ASGI app."""
    capture = _Capture()

    async def receive():  # pragma: no cover - never called
        return {"type": "http.disconnect"}

    await build_asgi_app()(_scope("GET", path), receive, capture)
    return capture


class _PingBackend:
    """The one backend method the readiness probe uses."""

    def __init__(self, healthy: bool) -> None:
        self._healthy = healthy

    async def ping(self) -> bool:
        if not self._healthy:
            raise RuntimeError("database is gone")
        return True


class _PingPool:
    """A pool stand-in: readiness must not need a real PostgreSQL."""

    def __init__(self, healthy: bool = True) -> None:
        self._healthy = healthy

    @asynccontextmanager
    async def connection(self):
        yield _PingBackend(self._healthy)


class _ExplodingPool:
    """Any use of the pool fails loudly -- that is the point for ``/livez``."""

    def connection(self):
        raise AssertionError("/livez must not touch the database")


@contextmanager
def _pool(value):
    """Swap the process pool for one request, then restore it."""
    from contact_manager import mcp_server

    saved = mcp_server.STATE.pool
    mcp_server.STATE.pool = value
    try:
        yield
    finally:
        mcp_server.STATE.pool = saved


async def test_manifest_needs_no_token_and_matches_the_contract():
    """The management plane holds no user credential, so this GET is anonymous;
    the document it reads has to validate against the platform contract."""
    capture = await _get(MANIFEST_PATH)
    assert capture.status == 200
    document = AppManifest.model_validate(capture.json())
    assert document.app_id == "contact"
    assert document.default_language in document.languages
    assert {permission.name for permission in document.permissions} == {READ, WRITE}
    assert all(
        permission.name.startswith("contact.") for permission in document.permissions
    )
    assert document.entry_points["mcp"].endswith("/mcp")
    assert set(document.health) == {"live", "ready"}


def test_manifest_path_is_served_by_the_gate():
    assert MANIFEST_PATH == AgentAppManifest.PATH
    assert MANIFEST_PATH == "/.well-known/agent-app.json"


async def test_livez_never_touches_the_database():
    """A liveness failure means "restart me", so it must not depend on anything
    a restart cannot fix -- a pool that raised on use is the proof."""
    with _pool(_ExplodingPool()):
        capture = await _get(LIVE_PATH)
    assert capture.status == 200
    assert capture.json() == {"status": "ok"}


async def test_readyz_without_a_pool_is_503():
    """The normal answer while the lifespan has not run -- and never a 401."""
    with _pool(None):
        capture = await _get(READY_PATH)
    assert capture.status == 503
    assert capture.json() == {"status": "unavailable"}


@pytest.mark.parametrize("healthy, expected", [(True, 200), (False, 503)])
async def test_readyz_reports_the_database_round_trip(healthy, expected):
    with _pool(_PingPool(healthy)):
        capture = await _get(READY_PATH)
    assert capture.status == expected


async def test_healthz_stays_an_alias_of_readyz():
    with _pool(_PingPool(True)):
        capture = await _get(HEALTH_PATH)
    assert capture.status == 200
    assert capture.json()["status"] == "ok"


# ── Body limits ──────────────────────────────────────────────────────────────


async def test_oversized_body_is_refused_with_413():
    """The limit, checked where it is implemented.

    At the app level this path is only reachable once a pool exists — the gate
    passes the request straight through while ``_POOL`` is ``None`` — so the
    behaviour is asserted on ``_drain`` itself rather than through a full
    request that would need a live pool to get there.
    """
    from contact_manager.mcp_server import MAX_BODY_BYTES, _BodyTooLarge, _drain

    async def receive():
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    with pytest.raises(_BodyTooLarge):
        await _drain(receive, MAX_BODY_BYTES)


async def test_drain_keeps_the_messages_for_replay():
    """The body is consumed here and handed back downstream, so it has to be
    buffered as well as measured."""
    from contact_manager.mcp_server import _drain

    chunks = [
        {"type": "http.request", "body": b"ab", "more_body": True},
        {"type": "http.request", "body": b"cd", "more_body": False},
    ]
    queue = list(chunks)

    async def receive():
        return queue.pop(0)

    body, messages = await _drain(receive, 1024)
    assert body == b"abcd"
    assert len(messages) == 2


async def test_without_a_pool_the_gate_defers_entirely():
    """Documented pass-through: the lifespan has not run, so the gate has no
    pool to resolve the token against and must not answer on its own."""
    from contact_manager import mcp_server

    capture = _Capture()
    raw = json.dumps(_tools_call("create_contact", {"name": "x"})).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    saved = mcp_server.STATE.pool
    mcp_server.STATE.pool = None
    try:
        await build_asgi_app()(_scope("POST", MCP_PATH, raw, "cm_x"), receive, capture)
    finally:
        mcp_server.STATE.pool = saved
    # The SDK answers, and it answers 401 because the credential is unknown.
    assert capture.status in (401, 403, 500)
    assert capture.status != 413
