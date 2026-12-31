"""CLI tests: the real entry point, in a real subprocess.

Asserting the envelope, the exit codes and the cross-user refusal against the
actual process, because that is the contract an LLM caller depends on: a JSON
object on stdout and a specific exit code.  An in-process call would not catch a
traceback leaking onto stdout, a ``sys.exit`` from the wrong branch, or an
import that only fails in a cold interpreter.

Two groups, deliberately separate:

* the **envelope** tests need no database at all — the CLI reads its credential
  before opening a connection, so a missing token is answered without one;
* the **account and address-book** tests need a real PostgreSQL and are skipped
  when the host is unreachable.  They provision through the identity library's
  own management verbs (``user create``, ``token issue``), because this service
  no longer owns an account table.

These are slow — every case pays the cold-start import cost — so the set is kept
small on purpose.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import uuid

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = (
    "import sys\n"
    "from contact_manager.cli import main\n"
    "sys.argv = ['contact-manager'] + %r\n"
    "main()\n"
)


def _run(args, token=None, extra_env=None):
    env = dict(os.environ)
    if token is not None:
        env["RHOSOCIAL_CONTACT_TOKEN"] = token
    else:
        env.pop("RHOSOCIAL_CONTACT_TOKEN", None)
        env.pop("RHOSOCIAL_CONTACT_TOKEN_FILE", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        [sys.executable, "-c", RUNNER % (args,)],  # noqa: UP031 - a tuple, not a format
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        # Generous, and measured rather than guessed: importing the CLI's
        # dependency tree costs about 12s in this environment.  A test that
        # drives several commands pays it each time, which is why the set is
        # small.
        timeout=180,
    )
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = None
    return proc.returncode, payload, proc.stdout, proc.stderr


def _quiet(stderr: str) -> str:
    """Drop the ORM's own log lines so an assertion shows the actual problem."""
    return "\n".join(
        line
        for line in (stderr or "").splitlines()
        if "DEBUG" not in line and "INFO" not in line
    )


# ── Envelope, independent of any database ────────────────────────────────────


def test_describe_emits_a_machine_readable_schema():
    code, payload, out, err = _run(["--describe"])
    assert code == 0, err
    assert payload is not None, "stdout was not a single JSON document"
    assert payload["name"] == "contact-manager"
    assert payload["output_format"].startswith("JSON envelope")
    assert set(payload["exit_codes"]) == {"0", "1", "2", "20", "40", "41", "42"}


def test_describe_documents_every_command_the_parser_accepts():
    """``--describe`` is the machine-readable contract, so it has to cover exactly
    the commands the parser accepts — no more, no fewer.

    Walked with the parent path kept, because the leaf names repeat across
    levels: ``delete`` is a top-level command and so is ``point delete``.
    """
    import argparse
    import contextlib
    import io

    from contact_manager.cli import _build_parser, _describe

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        try:
            _describe()
        except SystemExit:
            pass
    documented = set(json.loads(buffer.getvalue())["commands"])

    found: set[str] = set()

    def walk(parser, prefix=""):
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for name, sub in action.choices.items():
                path = f"{prefix}{name}"
                found.add(path)
                walk(sub, prefix=f"{path} ")

    walk(_build_parser())
    # Grouping nodes take a subcommand rather than doing anything themselves.
    found -= {"user", "token", "point", "vcard"}

    assert found == documented, (
        f"undocumented: {sorted(found - documented)}; "
        f"documented but unreachable: {sorted(documented - found)}"
    )


def test_missing_command_is_an_argument_error():
    code, payload, out, err = _run([])
    assert code == 2
    assert payload["error"]["code"] == "MISSING_COMMAND"


def test_subcommand_is_required():
    code, payload, out, err = _run(["point"])
    assert code == 2
    assert payload["error"]["code"] == "MISSING_COMMAND"


def test_no_token_is_unauthenticated_without_touching_the_database():
    """The credential is read before the pool is built, so a caller with no
    token is refused even when the database is unreachable."""
    code, payload, out, err = _run(
        ["whoami"],
        extra_env={
            # Point at a host that cannot answer, so a connection attempt
            # would surface as CONFIG_ERROR rather than UNAUTHENTICATED.
            "RHOSOCIAL_CONTACT_DB_HOST": "127.0.0.1",
            "RHOSOCIAL_CONTACT_DB_PORT": "1",
        },
    )
    assert code == 41, (code, out, _quiet(err))
    assert payload["error"]["code"] == "UNAUTHENTICATED"


def test_stdout_is_always_a_single_json_document():
    """A traceback on stdout would break every caller that parses the envelope."""
    code, payload, out, err = _run(["whoami"], token="not-a-real-token")
    assert payload is not None
    assert out.count("\n") == 1, out


def test_a_console_deployment_refuses_the_cli():
    code, payload, out, err = _run(
        ["whoami"],
        extra_env={
            "RHOSOCIAL_CONTACT_IDENTITY_SYSTEM": "agentplane",
            "RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER": "https://id.example.com/realms/x",
            "RHOSOCIAL_CONTACT_PUBLIC_URL": "https://contact.example.com",
        },
    )
    assert code == 1, (code, out, _quiet(err))
    assert payload["error"]["code"] == "STANDALONE_ONLY"


# ── Against a live database ──────────────────────────────────────────────────


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2.0):
            return True
    except OSError:
        return False


@pytest.fixture(scope="module")
def cli_schema():
    """Skip when PostgreSQL is unreachable; otherwise ensure the schema exists.

    Creating is idempotent (``IF NOT EXISTS``) and nothing is dropped, so this
    cannot disturb another module.
    """
    import asyncio

    from rhosocial.activerecord.backend.errors import DatabaseError

    from contact_manager.config import get_db_config

    try:
        config = get_db_config()
    except DatabaseError as exc:
        pytest.skip(f"no database configuration: {exc}")
    if not _reachable(config.host, config.port):
        pytest.skip(f"PostgreSQL at {config.host}:{config.port} is unreachable")

    from contact_manager.db import close_pool, connection, create_pool
    from contact_manager.models.impl.postgres import create_all

    async def _ensure():
        pool = await create_pool()
        try:
            async with connection(pool) as backend:
                await create_all(backend)
        finally:
            await close_pool(pool)

    asyncio.run(_ensure())


@pytest.fixture(scope="module")
def cli_account(cli_schema):
    """One account and token, created through the real CLI entry point."""
    username = f"cli{uuid.uuid4().hex[:8]}"
    code, payload, out, err = _run(
        ["user", "create", "--username", username, "--password", "cli-password"]
    )
    if code != 0:  # pragma: no cover - the database has to be up for this module
        pytest.skip(f"cannot provision an account: {err or out}")
    user_id = payload["data"]["user_id"]
    code, issued, _, err = _run(
        ["token", "issue", "--user", str(user_id), "--scope", ",".join(_scopes())]
    )
    if code != 0:  # pragma: no cover
        pytest.skip(f"cannot mint a token: {err}")
    return {
        "user_id": user_id,
        "username": username,
        "token": issued["data"]["token"],
        "scopes": issued["data"]["scopes"],
    }


@pytest.fixture(scope="module")
def cli_other(cli_account):
    username = f"cli{uuid.uuid4().hex[:8]}"
    code, payload, _, err = _run(["user", "create", "--username", username])
    if code != 0:  # pragma: no cover
        pytest.skip("cannot provision a second account")
    code, issued, _, err = _run(
        ["token", "issue", "--user", str(payload["data"]["user_id"]),
         "--scope", ",".join(_scopes())]
    )
    if code != 0:  # pragma: no cover
        pytest.skip("cannot mint a second token")
    return {"user_id": payload["data"]["user_id"], "token": issued["data"]["token"]}


def _scopes():
    from contact_manager.scopes import SCOPES

    return SCOPES


def test_whoami_reports_the_caller(cli_account):
    code, payload, out, err = _run(["whoami"], token=cli_account["token"])
    assert code == 0, err
    assert payload["data"]["username"] == cli_account["username"]
    assert payload["data"]["user_id"] == str(cli_account["user_id"])
    assert payload["data"]["status"] == "active"


def test_create_then_get(cli_account):
    token = cli_account["token"]
    code, created, _, err = _run(
        ["create", "--name", "张三", "--mobile", "13800000000", "--tags", "a,b"],
        token=token,
    )
    assert code == 0, err
    assert created["data"]["tags"] == ["a", "b"]
    assert created["data"]["points"]["mobile"][0]["value"] == "13800000000"
    code, got, _, _ = _run(["get", "--id", str(created["data"]["id"])], token=token)
    assert code == 0
    assert got["data"]["id"] == created["data"]["id"]


def test_search_finds_by_pinyin(cli_account):
    token = cli_account["token"]
    code, created, _, _ = _run(
        ["create", "--name", "欧阳修", "--mobile", "13800000002"], token=token
    )
    assert code == 0
    for keyword in ("ouyangxiu", "oyx", "13800000002"):
        code, found, _, _ = _run(["search", "--keyword", keyword], token=token)
        assert code == 0, keyword
        assert created["data"]["id"] in [c["id"] for c in found["data"]["items"]], keyword


def test_another_users_contact_reads_as_not_found(cli_account, cli_other):
    code, created, _, _ = _run(
        ["create", "--name", f"私有{uuid.uuid4().hex[:6]}"], token=cli_account["token"]
    )
    assert code == 0
    code, payload, _, _ = _run(["get", "--id", str(created["data"]["id"])], token=cli_other["token"])
    assert code == 20
    assert payload["error"]["code"] == "NOT_FOUND"


def test_a_revoked_token_stops_working(cli_account):
    """A fresh account, so the shared fixture's token stays usable."""
    username = f"rev{uuid.uuid4().hex[:8]}"
    code, created, _, _ = _run(["user", "create", "--username", username])
    assert code == 0
    user_id = created["data"]["user_id"]
    code, issued, _, _ = _run(
        ["token", "issue", "--user", str(user_id), "--scope", _scopes()[0]]
    )
    assert code == 0
    token = issued["data"]["token"]
    assert _run(["whoami"], token=token)[0] == 0
    code, _, _, _ = _run(["token", "revoke", "--token", token])
    assert code == 0
    code, payload, _, _ = _run(["whoami"], token=token)
    assert code == 41
    assert payload["error"]["code"] == "UNAUTHENTICATED"


def test_a_deactivated_account_is_refused(cli_account):
    username = f"off{uuid.uuid4().hex[:8]}"
    code, created, _, _ = _run(
        ["user", "create", "--username", username, "--password", "x"]
    )
    assert code == 0
    user_id = created["data"]["user_id"]
    code, issued, _, _ = _run(
        ["token", "issue", "--user", str(user_id), "--scope", _scopes()[0]]
    )
    assert code == 0
    token = issued["data"]["token"]
    code, _, _, err = _run(["user", "deactivate", "--id", str(user_id)])
    assert code == 0, err
    code, _, _, _ = _run(["whoami"], token=token)
    assert code == 41


def test_an_unknown_scope_is_refused(cli_account):
    code, payload, _, _ = _run(
        ["token", "issue", "--user", str(cli_account["user_id"]), "--scope", "contacts:admin"]
    )
    assert code == 40
    assert "unknown scope" in payload["error"]["message"]
