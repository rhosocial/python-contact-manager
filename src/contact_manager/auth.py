# src/contact_manager/auth.py
"""Which scope each MCP tool needs.

One job: :data:`TOOL_SCOPES` answers "may this credential call this tool?"
Enforcement does not live here.  It is agentplane's ``ScopeEnforcement`` at the
ASGI layer, wired by ``build_mcp_app`` in :mod:`contact_manager.mcp_server`,
because an HTTP 403 is only producible there — a ``ServerMiddleware`` would
surface as a JSON-RPC error under a 200, and no client can act on that.

``whoami`` is the one tool that needs no scope: it reports the caller's own
identity and reveals nothing about other users, so a credential with no grants
must still be able to find out who it is.
"""

from __future__ import annotations

from collections.abc import Mapping

from rhosocial.agentplane.security.scopes import NO_SCOPE

from .models.user import READ, WRITE

CLIENT_ID = "contact-manager"

#: Which scope each tool needs.  ``whoami`` is absent on purpose and is
#: declared as needing none in :data:`MCP_TOOL_SCOPES`.
#:
#: Two scopes for the whole address book, deliberately without a third for
#: contact points: a token that may edit a contact must be able to edit its phone
#: numbers.  Splitting them would produce a state where the contact is editable
#: and its details are not.
TOOL_SCOPES: Mapping[str, str] = {
    "get_contact": READ,
    "get_contact_card": READ,
    "list_contacts": READ,
    "search_contacts": READ,
    "create_contact": WRITE,
    "update_contact": WRITE,
    "delete_contact": WRITE,
    "add_contact_point": WRITE,
    "update_contact_point": WRITE,
    "delete_contact_point": WRITE,
    "import_vcard": WRITE,
    "export_vcard": READ,
}

#: The map the MCP assembly actually receives.  agentplane's policy refuses a
#: ``tools/call`` whose name is absent from it, so every registered tool has to
#: appear — including the one that needs no scope, spelled as ``NO_SCOPE``.
MCP_TOOL_SCOPES: Mapping[str, str] = {**TOOL_SCOPES, "whoami": NO_SCOPE}
