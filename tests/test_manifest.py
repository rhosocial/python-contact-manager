"""The application manifest: the document the management plane reads.

Pure model checks -- no database, no ASGI app.  The published document is also
asserted end to end in ``test_scopes.py``; this file is about the contract on
its own: the permission namespace, the URL fields, and the validation that
refuses a document the console would have to guess at.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from contact_manager.config import get_server_config
from contact_manager.manifest import AgentAppManifest, AppManifest, PermissionDescriptor
from contact_manager.models import SCOPES


def _manifest() -> AppManifest:
    """This service's document, built the way the server builds it."""
    return AgentAppManifest(get_server_config()).build()


def test_manifest_permissions_are_the_scope_vocabulary():
    """The console grants what the tools are gated by; a second list would drift."""
    manifest = _manifest()
    assert manifest.app_id == "contact"
    assert tuple(permission.name for permission in manifest.permissions) == SCOPES


def test_manifest_urls_name_the_public_deployment():
    manifest = _manifest()
    base = get_server_config().public_url.rstrip("/")
    assert manifest.entry_points == {"mcp": f"{base}/mcp"}
    assert manifest.health == {"live": f"{base}/livez", "ready": f"{base}/readyz"}


def test_manifest_has_no_card_without_a_web_end():
    """A link widget needs somewhere to point; this service has no web UI."""
    manifest = _manifest()
    assert manifest.widgets == ()
    assert manifest.feeds == ()


def test_manifest_binds_the_standalone_credentials():
    """A standalone deployment checks its own opaque tokens, so there is no
    issuer or audience for the management plane to map."""
    manifest = _manifest()
    assert manifest.identity["binding"] == "opaque_token"
    assert manifest.identity["scopes"] == list(SCOPES)
    assert "audience" not in manifest.identity


def test_manifest_rejects_a_permission_outside_its_app_id():
    with pytest.raises(ValidationError):
        AppManifest(
            app_id="contact",
            name="Contact Manager",
            version="0.1.0",
            languages=("en",),
            default_language="en",
            permissions=(PermissionDescriptor(name="other.contacts:read"),),
        )


def test_manifest_rejects_an_undeclared_default_language():
    with pytest.raises(ValidationError):
        AppManifest(
            app_id="contact",
            name="Contact Manager",
            version="0.1.0",
            languages=("en",),
            default_language="ja",
        )


def test_manifest_rejects_a_non_http_entry_point():
    with pytest.raises(ValidationError):
        AppManifest(
            app_id="contact",
            name="Contact Manager",
            version="0.1.0",
            languages=("en",),
            default_language="en",
            entry_points={"web": "ftp://example.com"},
        )
