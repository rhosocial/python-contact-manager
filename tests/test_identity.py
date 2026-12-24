"""Identity: the mode selector, the credential source, and the row-owner key.

No database: the DDL is rendered from the dialect and the ownership predicate
from the generated SQL, which asserts the contract directly instead of checking
one instance of it.  The one thing that needs a real server — a Keycloak JWT
verifying against a live JWKS — is opt-in integration territory and lives
elsewhere; here the source *selection* and its wiring are what is covered.
"""

from __future__ import annotations

import pytest
from rhosocial.agentplane.security import JwtTokenVerifier

from contact_manager.config import (
    DEFAULT_IDENTITY_AUDIENCE,
    JWKS_PATH,
    IdentityConfig,
    IdentitySystem,
    ServerConfig,
)
from contact_manager.credentials import (
    ApiTokenCredentialSource,
    CredentialSources,
    SdkTokenVerifier,
)
from contact_manager.errors import ConfigurationError, Unauthenticated
from contact_manager.identity import (
    current_user_id,
    reset_cli_user,
    set_cli_user,
)
from contact_manager.models import Contact, ContactPoint, User
from contact_manager.schema import TABLE_EXPRESSIONS
from contact_manager.tables import ALL_TABLES

CONSOLE_ENV = {
    "CONTACT_IDENTITY_SYSTEM": "agentplane",
    "CONTACT_IDENTITY_OAUTH_ISSUER": "https://id.example.com/realms/rhosocial",
    "CONTACT_PUBLIC_URL": "https://contact.example.com",
}


@pytest.fixture
def clean_identity_env(monkeypatch):
    """Start from a process that names no identity system at all."""
    names = (
        "CONTACT_IDENTITY_SYSTEM",
        "CONTACT_IDENTITY_OAUTH_ISSUER",
        "CONTACT_IDENTITY_OAUTH_AUDIENCE",
        "CONTACT_IDENTITY_OAUTH_JWKS_URI",
        "CONTACT_IDENTITY_RESOURCE",
        "CONTACT_PUBLIC_URL",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


# ── The selector ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, expected", [("local", "local"), ("AGENTPLANE ", "agentplane")])
def test_the_selector_reads_either_mode(raw, expected):
    assert IdentitySystem.parse(raw).value == expected


@pytest.mark.parametrize("raw", ["", "   ", "keycloak", "Local)"])
def test_an_unknown_selector_is_a_configuration_error(raw):
    with pytest.raises(ConfigurationError):
        IdentitySystem.parse(raw)


def test_the_default_is_standalone(clean_identity_env):
    """A deployment that says nothing keeps the mode it had before the switch
    existed: its own users, its own tokens, no Keycloak in the path."""
    identity = IdentityConfig.from_environment()
    assert identity.system is IdentitySystem.LOCAL
    assert identity.is_console is False
    assert identity.issuer is None


def test_console_mode_reads_the_canonical_block(clean_identity_env):
    for name, value in CONSOLE_ENV.items():
        clean_identity_env.setenv(name, value)
    identity = IdentityConfig.from_environment()
    assert identity.system is IdentitySystem.AGENTPLANE
    assert identity.is_console is True
    assert identity.issuer == CONSOLE_ENV["CONTACT_IDENTITY_OAUTH_ISSUER"]
    # The two names every sibling application also reads, with this app's own
    # audience as the default.
    assert identity.audience == DEFAULT_IDENTITY_AUDIENCE
    assert identity.resource == "https://contact.example.com/mcp"
    assert identity.jwks_endpoint() == (
        CONSOLE_ENV["CONTACT_IDENTITY_OAUTH_ISSUER"] + JWKS_PATH
    )


def test_console_mode_honours_explicit_jwks_and_resource(clean_identity_env):
    for name, value in CONSOLE_ENV.items():
        clean_identity_env.setenv(name, value)
    clean_identity_env.setenv("CONTACT_IDENTITY_RESOURCE", " https://mcp.example.com/mcp ")
    clean_identity_env.setenv("CONTACT_IDENTITY_OAUTH_JWKS_URI", "https://keys.example.com/jwks")
    clean_identity_env.setenv("CONTACT_IDENTITY_OAUTH_AUDIENCE", "contact-api")
    identity = IdentityConfig.from_environment()
    assert identity.resource == "https://mcp.example.com/mcp"
    assert identity.jwks_endpoint() == "https://keys.example.com/jwks"
    assert identity.audience == "contact-api"


def test_console_mode_requires_the_issuer():
    """Without it there is nothing to verify a signature against, so this is a
    startup failure rather than a service that refuses every request."""
    with pytest.raises(ConfigurationError, match="OAUTH_ISSUER"):
        IdentityConfig(
            system=IdentitySystem.AGENTPLANE,
            resource="https://contact.example.com/mcp",
        )


def test_console_mode_requires_the_resource():
    with pytest.raises(ConfigurationError, match="RESOURCE"):
        IdentityConfig(
            system=IdentitySystem.AGENTPLANE,
            issuer="https://id.example.com/realms/rhosocial",
        )


@pytest.mark.parametrize("field, value", [
    ("CONTACT_IDENTITY_OAUTH_ISSUER", "https://id.example.com/realms/rhosocial"),
    ("CONTACT_IDENTITY_OAUTH_AUDIENCE", "contact"),
    ("CONTACT_IDENTITY_OAUTH_JWKS_URI", "https://id.example.com/certs"),
    ("CONTACT_IDENTITY_RESOURCE", "https://contact.example.com/mcp"),
])
def test_standalone_mode_refuses_console_coordinates(clean_identity_env, field, value):
    """One deployment selects exactly one system: a process holding both could
    be switched per request by accident."""
    clean_identity_env.setenv("CONTACT_IDENTITY_SYSTEM", "local")
    clean_identity_env.setenv(field, value)
    with pytest.raises(ConfigurationError, match="exactly one"):
        IdentityConfig.from_environment()


def test_standalone_mode_has_no_authorization_server_but_still_names_a_resource():
    identity = IdentityConfig(system=IdentitySystem.LOCAL)
    server = ServerConfig(public_url="https://contact.example.com")
    assert identity.jwks_endpoint() is None
    assert identity.resource_url(server.public_url) == "https://contact.example.com/mcp"
    assert identity.issuer_url(server.public_url) == "https://contact.example.com"


# ── The credential source ────────────────────────────────────────────────────


def test_standalone_mode_selects_the_token_table():
    source = CredentialSources.from_identity(IdentityConfig())
    assert isinstance(source, ApiTokenCredentialSource)
    assert source.metadata() is None


def test_console_mode_selects_the_jwks_verifier():
    identity = IdentityConfig(
        system=IdentitySystem.AGENTPLANE,
        issuer="https://id.example.com/realms/rhosocial",
        audience="contact",
        resource="https://contact.example.com/mcp",
    )
    source = CredentialSources.from_identity(identity)
    assert isinstance(source, JwtTokenVerifier)
    # Asymmetric only: a JWKS publishes public keys, so an HMAC algorithm
    # derived from one is the algorithm-confusion forgery.
    assert all(not algorithm.upper().startswith("HS") for algorithm in source.algorithms)
    assert source.issuer == identity.issuer
    assert source.audience == ("contact",)
    assert source.metadata()["authorization_servers"] == [identity.issuer]


def test_the_sdk_verifier_is_the_source_itself_when_it_already_speaks_the_dialect():
    """agentplane's verifier returns ``AccessToken`` itself and needs no
    database, so wrapping it would add a layer and lose its claims."""
    identity = IdentityConfig(
        system=IdentitySystem.AGENTPLANE,
        issuer="https://id.example.com/realms/rhosocial",
        resource="https://contact.example.com/mcp",
    )
    source = CredentialSources.from_identity(identity)
    assert CredentialSources.sdk_verifier(source) is source


def test_the_sdk_verifier_wraps_a_source_that_needs_the_pool():
    source = ApiTokenCredentialSource()
    verifier = CredentialSources.sdk_verifier(source)
    assert isinstance(verifier, SdkTokenVerifier)
    assert verifier.source is source


class _Source:
    """A source that records being asked, so the wiring can be observed."""

    def __init__(self, principal):
        self.principal = principal
        self.calls = 0

    def metadata(self):
        return None

    async def verify(self, token):
        self.calls += 1
        return self.principal


class _Pool:
    def connection(self):  # pragma: no cover - never entered directly
        raise AssertionError("the opener is what enters the scope")


class _Opener:
    """Records that a connection scope was opened around the resolution."""

    def __init__(self) -> None:
        self.opened = 0

    def __call__(self, pool):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _scope():
            self.opened += 1
            yield None

        return _scope()


async def test_the_wrapper_opens_a_connection_scope_only_when_there_is_a_pool():
    from rhosocial.agentplane.security import Principal

    source = _Source(Principal(subject="sub-a"))
    opener = _Opener()

    no_pool = SdkTokenVerifier(source, pool=lambda: None, connection=opener)
    assert (await no_pool.verify("t")).subject == "sub-a"
    assert opener.opened == 0

    with_pool = SdkTokenVerifier(source, pool=lambda: _Pool(), connection=opener)
    assert (await with_pool.verify("t")).subject == "sub-a"
    assert opener.opened == 1
    assert source.calls == 2


# ── The row-owner key ────────────────────────────────────────────────────────


def test_an_integer_is_not_a_row_owner():
    """The column is text; an integer id would have to be converted at every
    boundary, and the two modes would stop sharing one predicate."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Contact(name="x", user_id=99999)


def test_the_cli_binding_hands_out_text():
    token = set_cli_user(7, "cm_test")
    try:
        assert current_user_id() == "7"
    finally:
        reset_cli_user(token)


def test_no_identity_raises():
    with pytest.raises(Unauthenticated):
        current_user_id()


def test_the_sdk_subject_is_the_identity_verbatim(monkeypatch):
    """A Keycloak ``sub`` is opaque text and is used as given — no parsing, no
    integer round trip, no projection onto a local row."""
    import contact_manager.identity as identity

    token = type("_Token", (), {"subject": "0d1a2b3c-keycloak-sub"})()
    monkeypatch.setattr(identity, "_access_token_lookup", lambda: (lambda: token))
    assert current_user_id() == "0d1a2b3c-keycloak-sub"


def test_a_subject_less_token_is_refused(monkeypatch):
    import contact_manager.identity as identity

    token = type("_Token", (), {"subject": None})()
    monkeypatch.setattr(identity, "_access_token_lookup", lambda: (lambda: token))
    with pytest.raises(Unauthenticated):
        current_user_id()


def test_rows_are_keyed_by_the_sub_in_the_scoped_read(offline_backend, as_user):
    """Console mode's column, asserted through the one scoped-read seam."""
    sub = "0d1a2b3c-keycloak-sub"
    with as_user(sub):
        sql, params = Contact.query().to_sql()
        point_sql, _ = ContactPoint.query().to_sql()
    assert '"user_id" = %s' in sql
    assert '"user_id" = %s' in point_sql
    assert sub in params


def test_rows_are_keyed_by_the_sub_in_the_owned_write(offline_backend, as_user):
    sub = "0d1a2b3c-keycloak-sub"
    with as_user(sub):
        contact = Contact(name="张三")
        point = ContactPoint(contact_id=1, kind="mobile", value="1")
        data = contact._prepare_save_data()
        point_data = point._prepare_save_data()
    assert data["user_id"] == sub
    assert point_data["user_id"] == sub
    assert isinstance(data["user_id"], str)


# ── The DDL ──────────────────────────────────────────────────────────────────


def _ddl(offline_backend, table: str) -> str:
    return next(
        factory(offline_backend.dialect).to_sql()[0]
        for name, factory in TABLE_EXPRESSIONS
        if name == table
    )


def test_the_row_owner_is_text_in_every_table(offline_backend):
    """A mode change is a deployment change, not a schema change: the owner
    column type is the same in both."""
    for table in ("cm_contacts", "cm_contact_points", "cm_api_tokens"):
        assert '"user_id" TEXT NOT NULL' in _ddl(offline_backend, table)


def test_a_locally_generated_uuid_is_the_standalone_key(offline_backend):
    users = _ddl(offline_backend, "cm_users")
    assert '"id" TEXT PRIMARY KEY' in users
    assert "SERIAL" not in users.upper()
    assert len({str(User(username="a").id), str(User(username="b").id)}) == 2


def test_contacts_carry_no_foreign_key_to_the_local_directory(offline_backend):
    """A foreign key would force a console deployment to keep a local account
    row for every Keycloak subject — a projection table in disguise."""
    contacts = _ddl(offline_backend, "cm_contacts")
    points = _ddl(offline_backend, "cm_contact_points")
    assert '"cm_users"' not in contacts
    assert '"cm_users"' not in points


def test_the_standalone_token_table_still_points_at_its_own_accounts(offline_backend):
    """``cm_api_tokens`` is standalone-only, so its owner is a local row."""
    tokens = _ddl(offline_backend, "cm_api_tokens")
    assert '"user_id" TEXT NOT NULL' in tokens
    assert 'REFERENCES "cm_users"("id") ON DELETE RESTRICT' in tokens


def test_there_is_no_projection_table():
    """Identity is the token's subject; a table mapping it onto a local row is
    what the console contract forbids."""
    assert set(ALL_TABLES) == {
        "cm_users",
        "cm_api_tokens",
        "cm_api_token_scopes",
        "cm_contacts",
        "cm_contact_points",
    }
