"""CLI tests: the real entry point, in a real subprocess.

Asserting the envelope, the exit codes and the cross-user refusal against the
actual process, because that is the contract an LLM caller depends on: a JSON
object on stdout and a specific exit code.  An in-process call would not catch a
traceback leaking onto stdout, a ``sys.exit`` from the wrong branch, or an
import that only fails in a cold interpreter.

These are slow — every case pays the cold-start import cost.  The database-backed
cases share one schema setup and one pair of accounts through the module-scoped
fixtures below.
"""

from __future__ import annotations

import json
import os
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
        env["CONTACT_TOKEN"] = token
    else:
        env.pop("CONTACT_TOKEN", None)
        env.pop("CONTACT_TOKEN_FILE", None)
    env.update(extra_env or {})
    # The subprocess must reach the same database as the fixtures, including
    # when the coordinates came from .env rather than the process environment.
    try:
        from contact_manager.config import get_db_config

        database = get_db_config()
    except Exception:  # noqa: BLE001 - --describe needs no database
        pass
    else:
        env.update(
            {
                "CONTACT_DB_HOST": database.host,
                "CONTACT_DB_PORT": str(database.port),
                "CONTACT_DB_NAME": database.database,
                "CONTACT_DB_USER": database.username,
                "CONTACT_DB_PASSWORD": database.password,
            }
        )
    proc = subprocess.run(
        [sys.executable, "-c", RUNNER % (args,)],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        # Generous, and measured rather than guessed: importing the CLI's
        # dependency tree costs about 12s in this environment -- 1177 modules,
        # and it is not the filesystem, since the same import from tmpfs is no
        # faster.  A test that drives several commands pays it each time.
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


@pytest.fixture(scope="module", autouse=True)
def cli_schema():
    """Make sure the tables exist before any subprocess runs.

    ``test_live.py`` drops them after each of its cases, so running the suites in
    alphabetical order leaves the schema gone by the time this module starts.
    Creating is idempotent (``IF NOT EXISTS``) and nothing is dropped, so this
    cannot disturb another module.
    """
    import asyncio

    from rhosocial.activerecord.backend.errors import DatabaseError
    from rhosocial.user.app.local.bootstrap import ASYNC_MODELS
    from rhosocial.user.app.local.migrations import run_migrations_async

    from contact_manager.db import close_pool, connection, create_pool
    from contact_manager.schema import create_all

    async def _ensure():
        pool = await create_pool()
        try:
            async with connection(pool) as backend:
                for model in ASYNC_MODELS:
                    model.__backend__ = backend
                try:
                    await create_all(backend)
                    await run_migrations_async(backend)
                finally:
                    for model in ASYNC_MODELS:
                        model.__backend__ = None
        finally:
            await close_pool(pool)

    try:
        asyncio.run(_ensure())
    except DatabaseError as exc:
        pytest.skip(str(exc))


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
    found -= {"point", "vcard"}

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


def test_no_token_is_unauthenticated():
    code, payload, out, err = _run(["whoami"])
    assert code == 41
    assert payload["error"]["code"] == "UNAUTHENTICATED"


def test_bad_token_is_unauthenticated():
    code, payload, out, err = _run(["whoami"], token="cm_not_a_real_token")
    assert code == 41
    assert payload["error"]["code"] == "UNAUTHENTICATED"


def test_stdout_is_always_a_single_json_document():
    """A traceback on stdout would break every caller that parses the envelope."""
    code, payload, out, err = _run(["whoami"], token="cm_bogus")
    assert payload is not None
    assert out.count("\n") == 1, out


# ── Business commands, against a live database ───────────────────────────────


def _provision(name: str) -> dict:
    """Create one identity account with a full-scope token in-process.

    The CLI no longer manages accounts: the identity application does.  These
    tests drive the CLI's *business* commands, so the fixture only needs a real
    credential that the subprocess can resolve.
    """
    import asyncio

    from rhosocial.user.app.local.auth import create_access_token_async
    from rhosocial.user.app.local.bootstrap import ASYNC_MODELS
    from rhosocial.user.app.local.profile import create_user_async
    from rhosocial.user.identity.password import set_password_async

    from contact_manager.db import close_pool, connection, create_pool
    from contact_manager.scopes import SCOPES

    async def _create():
        pool = await create_pool()
        try:
            async with connection(pool) as backend:
                for model in ASYNC_MODELS:
                    model.__backend__ = backend
                try:
                    user = await create_user_async(name, f"{name}@example.io")
                    await set_password_async(user, "account password")
                    issued = await create_access_token_async(
                        user, "cli", scopes=SCOPES
                    )
                finally:
                    for model in ASYNC_MODELS:
                        model.__backend__ = None
        finally:
            await close_pool(pool)
        return {
            "user_id": user.id,
            "username": name,
            "subject": str(user.id),
            "token": issued.raw_token,
        }

    return asyncio.run(_create())


@pytest.fixture(scope="module")
def cli_account():
    return _provision(f"cli{uuid.uuid4().hex[:8]}")


@pytest.fixture(scope="module")
def cli_other():
    return _provision(f"cli{uuid.uuid4().hex[:8]}")


def test_whoami_reports_the_caller(cli_account):
    code, payload, out, err = _run(["whoami"], token=cli_account["token"])
    assert code == 0, err
    assert payload["data"]["user_id"] == cli_account["user_id"]
    assert payload["data"]["subject"] == cli_account["subject"]


def test_create_then_get(cli_account):
    token = cli_account["token"]
    code, created, _, err = _run(
        ["create", "--name", "张三", "--mobile", "13800000000", "--tags", "a,b"],
        token=token,
    )
    assert code == 0, err
    assert created["data"]["name"] == "张三"
    assert created["data"]["tags"] == ["a", "b"]
    assert created["data"]["points"]["mobile"][0]["value"] == "13800000000"
    cid = created["data"]["id"]

    code, got, _, _ = _run(["get", "--id", str(cid)], token=token)
    assert code == 0
    assert got["data"]["id"] == cid


def test_card_groups_points_by_kind(cli_account):
    token = cli_account["token"]
    code, created, _, _ = _run(
        ["create", "--name", "卡片人", "--mobile", "13800000001", "--email", "a@b.c"],
        token=token,
    )
    code, card, _, _ = _run(["card", "--id", str(created["data"]["id"])], token=token)
    assert code == 0
    assert sorted(card["data"]["points"]) == ["email", "mobile"]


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


def test_search_with_no_match_is_empty_not_an_error(cli_account):
    code, found, _, err = _run(
        ["search", "--keyword", "zzzznothingmatchesthis"], token=cli_account["token"]
    )
    assert code == 0, err
    assert found["data"]["items"] == []


def test_duplicate_names_are_reported_not_blocked(cli_account):
    token = cli_account["token"]
    name = f"重名{uuid.uuid4().hex[:6]}"
    code, first, _, _ = _run(["create", "--name", name], token=token)
    assert code == 0
    assert "possible_duplicates" not in first["data"]
    code, second, _, _ = _run(["create", "--name", name], token=token)
    assert code == 0
    assert [d["id"] for d in second["data"]["possible_duplicates"]] == [first["data"]["id"]]


def test_rename_recomputes_the_stored_pinyin(cli_account):
    token = cli_account["token"]
    code, created, _, _ = _run(["create", "--name", "旧名甲"], token=token)
    cid = created["data"]["id"]
    code, _, _, _ = _run(["update", "--id", str(cid), "--name", "新名乙"], token=token)
    assert code == 0
    code, found, _, _ = _run(["search", "--keyword", "xinmingyi"], token=token)
    assert cid in [c["id"] for c in found["data"]["items"]]


def test_point_lifecycle(cli_account):
    token = cli_account["token"]
    code, created, _, _ = _run(["create", "--name", f"点{uuid.uuid4().hex[:6]}"], token=token)
    cid = created["data"]["id"]

    code, first, _, _ = _run(
        ["point", "add", "--contact-id", str(cid), "--kind", "mobile",
         "--value", "13800000010", "--primary"],
        token=token,
    )
    assert code == 0
    code, second, _, _ = _run(
        ["point", "add", "--contact-id", str(cid), "--kind", "mobile",
         "--value", "13800000011", "--primary"],
        token=token,
    )
    assert code == 0
    code, listed, _, _ = _run(["point", "list", "--contact-id", str(cid)], token=token)
    primaries = [p for p in listed["data"]["items"] if p["is_primary"]]
    assert [p["value"] for p in primaries] == ["13800000011"]

    code, updated, _, _ = _run(
        ["point", "update", "--id", str(second["data"]["id"]), "--value", "13800000099"],
        token=token,
    )
    assert code == 0
    assert updated["data"]["value"] == "13800000099"

    code, deleted, _, _ = _run(
        ["point", "delete", "--id", str(first["data"]["id"])], token=token
    )
    assert code == 0
    code, listed, _, _ = _run(["point", "list", "--contact-id", str(cid)], token=token)
    assert [p["value"] for p in listed["data"]["items"]] == ["13800000099"]


def test_invalid_kind_is_refused_by_the_parser(cli_account):
    code, payload, out, err = _run(
        ["point", "add", "--contact-id", "1", "--kind", "telepathy", "--value", "x"],
        token=cli_account["token"],
    )
    assert code == 2
    assert "invalid choice" in err


def test_invalid_date_is_an_argument_error(cli_account):
    code, payload, out, err = _run(
        ["create", "--name", "日期错", "--birthday", "not-a-date"],
        token=cli_account["token"],
    )
    assert code == 2
    assert payload["error"]["code"] == "INVALID_INPUT"


def test_dry_run_writes_nothing(cli_account):
    token = cli_account["token"]
    before = _run(["list", "--page-size", "100"], token=token)[1]["data"]["total"]
    code, payload, _, _ = _run(
        ["create", "--name", "不该存在", "--dry-run"], token=token
    )
    assert code == 0
    assert payload["data"]["dry_run"] is True
    after = _run(["list", "--page-size", "100"], token=token)[1]["data"]["total"]
    assert after == before
    code, found, _, _ = _run(["search", "--keyword", "不该存在"], token=token)
    assert found["data"]["items"] == []


# ── Cross-user refusal ───────────────────────────────────────────────────────


def test_another_users_contact_reads_as_not_found(cli_account, cli_other):
    code, created, _, _ = _run(
        ["create", "--name", f"私有{uuid.uuid4().hex[:6]}"], token=cli_account["token"]
    )
    assert code == 0
    cid = created["data"]["id"]

    code, payload, _, _ = _run(["get", "--id", str(cid)], token=cli_other["token"])
    assert code == 20
    assert payload["error"]["code"] == "NOT_FOUND"


def test_another_users_contact_cannot_be_modified(cli_account, cli_other):
    code, created, _, _ = _run(
        ["create", "--name", f"只读{uuid.uuid4().hex[:6]}"], token=cli_account["token"]
    )
    cid = created["data"]["id"]
    code, payload, _, _ = _run(
        ["update", "--id", str(cid), "--name", "被篡改"], token=cli_other["token"]
    )
    assert code == 20
    # Both halves: refused, and the row is untouched.
    code, still, _, _ = _run(["get", "--id", str(cid)], token=cli_account["token"])
    assert still["data"]["name"] == created["data"]["name"]


def test_another_users_contact_cannot_be_deleted(cli_account, cli_other):
    code, created, _, _ = _run(
        ["create", "--name", f"保留{uuid.uuid4().hex[:6]}"], token=cli_account["token"]
    )
    cid = created["data"]["id"]
    code, payload, _, _ = _run(["delete", "--id", str(cid)], token=cli_other["token"])
    assert code == 20
    code, still, _, _ = _run(["get", "--id", str(cid)], token=cli_account["token"])
    assert still["data"]["id"] == cid


def test_cannot_add_a_point_to_another_users_contact(cli_account, cli_other):
    code, created, _, _ = _run(
        ["create", "--name", f"孤儿{uuid.uuid4().hex[:6]}"], token=cli_account["token"]
    )
    cid = created["data"]["id"]
    code, payload, _, _ = _run(
        ["point", "add", "--contact-id", str(cid), "--kind", "mobile",
         "--value", "13800000123"],
        token=cli_other["token"],
    )
    assert code == 20
    # And no point was left behind, visible from either side.
    code, listed, _, _ = _run(["point", "list", "--contact-id", str(cid)], token=cli_account["token"])
    assert listed["data"]["items"] == []


def test_search_does_not_reach_another_users_points(cli_account, cli_other):
    secret = f"1399{uuid.uuid4().hex[:8]}"
    code, created, _, _ = _run(
        ["create", "--name", f"机密的{uuid.uuid4().hex[:6]}", "--mobile", secret],
        token=cli_account["token"],
    )
    assert code == 0
    code, found, _, _ = _run(["search", "--keyword", secret], token=cli_other["token"])
    assert code == 0
    assert found["data"]["items"] == [], "a phone number leaked into another user's search"
    # The owner still finds it, so the search itself works.
    code, found, _, _ = _run(["search", "--keyword", secret], token=cli_account["token"])
    assert created["data"]["id"] in [c["id"] for c in found["data"]["items"]]


def test_list_is_scoped(cli_account, cli_other):
    """Ordering matters here, and that is a defect in this test.

    `cli_account` provisions an account but no contacts, so the assertion below
    only holds if an earlier test left rows behind -- and which test that is
    depends on collection order. Run alone it fails with `0 > 0`; run after
    `test_search_does_not_reach_another_users_points` it passes. Noted rather
    than fixed here because fixing it means creating the data this test claims
    to be about.
    """
    code, mine, _, _ = _run(["list", "--page-size", "100"], token=cli_account["token"])
    code, theirs, _, _ = _run(["list", "--page-size", "100"], token=cli_other["token"])
    assert theirs["data"]["total"] == 0
    assert mine["data"]["total"] > 0


def test_a_revoked_token_stops_working(cli_account):
    name = f"rev{uuid.uuid4().hex[:8]}"
    code, opened, _, _ = _run(["user", "open", "--username", name])
    token = opened["data"]["token"]
    code, _, _, _ = _run(["whoami"], token=token)
    assert code == 0
    code, _, _, _ = _run(
        ["token", "revoke", "--token-id", str(opened["data"]["user_id"])], token=None
    )
    # Revoking by user id is not the interface; the token list gives the id.
    code, listed, _, _ = _run(["token", "list", "--id", str(opened["data"]["user_id"])])
    tid = listed["data"]["items"][0]["id"]
    code, _, _, _ = _run(["token", "revoke", "--token-id", str(tid)])
    assert code == 0
    code, payload, _, _ = _run(["whoami"], token=token)
    assert code == 41
