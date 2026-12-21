"""Offline tests: no database needed.

Identity context, generated SQL, DDL rendering, validation, and the name
normalisation / pinyin derivation.  The isolation contract is asserted through
generated SQL rather than by observing results, because that checks the contract
directly instead of checking one instance of it.
"""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from contact_manager.auth import TOOL_SCOPES
from contact_manager.errors import Unauthenticated
from contact_manager.models import (
    POINT_KINDS,
    SCOPES,
    SORTABLE_FIELDS,
    Contact,
    ContactPoint,
    normalize_name,
    pinyin_search_key,
)
from contact_manager.schema import DROP_ORDER, INDEX_EXPRESSIONS, TABLE_EXPRESSIONS
from contact_manager.tables import ALL_TABLES, TABLE_PREFIX


def _persisted(record):
    """Mark a record as already stored, so ``_prepare_save_data`` takes the
    UPDATE branch.

    ``is_new_record`` is ``pk is None or not _is_from_db``
    (``interface/model.py:373-384``), so setting the primary key alone is not
    enough — the flag has to be set too.  There is no public setter for it.
    """
    record.id = 1
    record._is_from_db = True
    record.reset_tracking()
    return record


# ── Table names ──────────────────────────────────────────────────────────────


def test_every_table_is_prefixed():
    """The prefix is what keeps this service disjoint in a shared database."""
    for name in ALL_TABLES:
        assert name.startswith(TABLE_PREFIX), name


def test_table_and_model_agree():
    """A typo in one place would only surface as a missing relation at runtime."""
    assert Contact.table_name() == "cm_contacts"
    assert ContactPoint.table_name() == "cm_contact_points"


def test_index_names_are_prefixed(offline_backend):
    """Index names are schema-global in PostgreSQL, so they must not collide."""
    for factory in INDEX_EXPRESSIONS:
        sql, _ = factory(offline_backend.dialect).to_sql()
        assert '"ix_cm_' in sql, sql


def test_drop_order_is_children_first():
    """A child dropped after its parent would need CASCADE; none is declared."""
    assert DROP_ORDER.index("cm_contact_points") < DROP_ORDER.index("cm_contacts")
    assert len(DROP_ORDER) == len(ALL_TABLES)


# ── Identity ─────────────────────────────────────────────────────────────────


def test_query_without_identity_raises(offline_backend):
    with pytest.raises(Unauthenticated):
        Contact.query().to_sql()


def test_query_with_identity_carries_the_filter(offline_backend, as_user):
    with as_user(7):
        sql, params = Contact.query().to_sql()
    assert '"user_id" = %s' in sql
    assert "7" in params


def test_both_owned_tables_are_scoped(offline_backend, as_user):
    """The point table is where a missed filter would be least obvious."""
    with as_user(7):
        assert '"user_id" = %s' in Contact.query().to_sql()[0]
        assert '"user_id" = %s' in ContactPoint.query().to_sql()[0]


def test_unscoped_drops_the_filter(offline_backend, as_user):
    with as_user(7):
        assert '"user_id" = %s' not in Contact.unscoped().to_sql()[0]
        assert '"user_id" = %s' not in ContactPoint.unscoped().to_sql()[0]


def test_soft_delete_filter_is_applied(offline_backend, as_user):
    with as_user(7):
        assert '"deleted_at" IS NULL' in Contact.query().to_sql()[0]


# ── DDL ──────────────────────────────────────────────────────────────────────


def test_contacts_ddl(offline_backend):
    sql, _ = (
        dict((n, f(offline_backend.dialect).to_sql()[0]) for n, f in TABLE_EXPRESSIONS)[
            "cm_contacts"
        ].__class__
        and next(
            f(offline_backend.dialect).to_sql()[0]
            for n, f in TABLE_EXPRESSIONS
            if n == "cm_contacts"
        ),
        None,
    )
    assert '"name_normalized" VARCHAR(100) NOT NULL' in sql
    assert '"name_pinyin" VARCHAR(200) NOT NULL' in sql
    assert '"birthday" DATE' in sql
    assert '"deleted_at"' in sql


def test_contacts_has_no_unique_constraint(offline_backend):
    """Duplicate names are legitimate, so no UNIQUE may appear on the table."""
    sql = next(
        f(offline_backend.dialect).to_sql()[0]
        for n, f in TABLE_EXPRESSIONS
        if n == "cm_contacts"
    )
    assert "UNIQUE" not in sql.upper()


def test_contact_points_cascade_from_contacts(offline_backend):
    sql = next(
        f(offline_backend.dialect).to_sql()[0]
        for n, f in TABLE_EXPRESSIONS
        if n == "cm_contact_points"
    )
    assert 'REFERENCES "cm_contacts"("id") ON DELETE CASCADE' in sql


# ── Name normalisation ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("张三", "张三"),
        ("张 三", "张三"),
        ("张　三", "张三"),  # ideographic space
        ("  Alice   Wang  ", "alicewang"),
        ("ALICE", "alice"),
        ("Ａｌｉｃｅ", "alice"),  # full-width latin folds to ASCII
    ],
)
def test_normalize_name(raw, expected):
    assert normalize_name(raw) == expected


def test_normalize_treats_spacing_variants_as_one_person():
    assert normalize_name("张三") == normalize_name("张 三") == normalize_name("张　三")
    assert normalize_name("Alice Wang") == normalize_name("alicewang")


def test_normalize_still_separates_different_names():
    assert normalize_name("张三") != normalize_name("张三丰")
    assert normalize_name("张三") != normalize_name("李四")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("张三", "zhangsan zs"),
        ("张三丰", "zhangsanfeng zsf"),
        ("欧阳修", "ouyangxiu oyx"),
        ("Alice Wang", "alicewang"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_pinyin_search_key(raw, expected):
    assert pinyin_search_key(raw) == expected


def test_pinyin_ignores_spacing():
    """Otherwise ``alicewang`` would not match a contact stored as ``Alice Wang``."""
    assert pinyin_search_key("Alice Wang") == pinyin_search_key("alicewang")
    assert pinyin_search_key("张 三") == pinyin_search_key("张三")


# ── Validation ───────────────────────────────────────────────────────────────


def test_name_must_not_be_empty():
    for bad in ("", "   "):
        with pytest.raises(ValidationError):
            Contact(name=bad)


def test_birthday_accepts_a_date():
    assert Contact(name="x", birthday=date(1990, 5, 17)).birthday == date(1990, 5, 17)


@pytest.mark.parametrize("kind", POINT_KINDS)
def test_every_kind_in_the_vocabulary_is_accepted(kind):
    assert ContactPoint(kind=kind, value="v").kind == kind


def test_kind_is_case_folded():
    assert ContactPoint(kind="  EMAIL ", value="v").kind == "email"


def test_unknown_kind_is_rejected():
    with pytest.raises(ValidationError):
        ContactPoint(kind="carrier-pigeon", value="v")


def test_point_value_must_not_be_empty():
    for bad in ("", "   "):
        with pytest.raises(ValidationError):
            ContactPoint(kind="mobile", value=bad)


def test_point_value_length_is_bounded():
    with pytest.raises(ValidationError):
        ContactPoint(kind="other", value="x" * 501)
    assert ContactPoint(kind="other", value="x" * 500).value == "x" * 500


def test_blank_label_becomes_none():
    assert ContactPoint(kind="mobile", value="v", label="   ").label is None


def test_tags_are_trimmed_and_compacted():
    assert Contact(name="x", tags=[" a ", "", "b", "  "]).tags == ["a", "b"]


# ── Derivation on write ──────────────────────────────────────────────────────


def test_prepare_save_data_derives_the_search_columns(offline_backend, as_user):
    with as_user(1):
        c = Contact(name="张 三")
        data = c._prepare_save_data()
    assert data["name_normalized"] == "张三"
    assert data["name_pinyin"] == "zhangsan zs"
    assert data["user_id"] == "1"


def test_rename_recomputes_both_derived_columns(offline_backend, as_user):
    """The whole reason the derivation is a save hook, not a validator."""
    with as_user(1):
        c = _persisted(Contact(name="张三"))
        c.name = "李四"
        data = c._prepare_save_data()
    assert data["name_normalized"] == "李四"
    assert data["name_pinyin"] == "lisi ls"


def test_update_without_a_name_does_not_recompute(offline_backend, as_user):
    """An UPDATE payload holds only dirty fields, so this needs no is_new check."""
    with as_user(1):
        c = _persisted(Contact(name="张三", company="Acme"))
        c.company = "Other"
        data = c._prepare_save_data()
    assert "name_pinyin" not in data
    assert data["company"] == "Other"


def test_tags_are_serialised_to_json(offline_backend, as_user):
    with as_user(1):
        data = Contact(name="x", tags=["a", "b"])._prepare_save_data()
    assert data["tags"] == '["a", "b"]'


def test_every_prepare_hook_runs(offline_backend, as_user):
    """Three mixins compose because the framework walks the whole MRO."""
    with as_user(1):
        data = Contact(name="张三", tags=["t"])._prepare_save_data()
    assert data["user_id"] == "1"  # UserOwnedMixin
    assert data["name_pinyin"] == "zhangsan zs"  # SearchableNameMixin
    assert data["tags"] == '["t"]'  # JsonbListMixin


# ── Scopes ───────────────────────────────────────────────────────────────────


def test_scope_vocabulary_is_closed():
    assert SCOPES == ("contact.contacts:read", "contact.contacts:write")


def test_every_tool_has_a_scope_except_whoami():
    assert set(TOOL_SCOPES) | {"whoami"} == {
        "whoami",
        "get_contact",
        "get_contact_card",
        "list_contacts",
        "search_contacts",
        "create_contact",
        "update_contact",
        "delete_contact",
        "add_contact_point",
        "update_contact_point",
        "delete_contact_point",
        "import_vcard",
        "export_vcard",
    }


def test_point_tools_reuse_the_contact_scopes():
    """A third scope would allow a contact you can edit but cannot reach."""
    for tool in (
        "add_contact_point",
        "update_contact_point",
        "delete_contact_point",
    ):
        assert TOOL_SCOPES[tool] == "contact.contacts:write"


def test_sortable_fields_are_a_closed_list():
    """``list_page`` falls back for anything not in it, so it must not be a free field."""
    assert "name_normalized" in SORTABLE_FIELDS
    assert "user_id" not in SORTABLE_FIELDS


class TestIdentitySystemSelection:
    """The identity system is a deployment choice with one implementation each."""

    def test_agentplane_mode_selects_the_jwt_source(self, monkeypatch):
        monkeypatch.setenv("CONTACT_IDENTITY_SYSTEM", "agentplane")
        monkeypatch.setenv("CONTACT_OAUTH_ISSUER", "https://issuer.example")
        from contact_manager.credentials import (
            AgentplaneTokenSource,
            selected_source,
        )

        assert isinstance(selected_source(None), AgentplaneTokenSource)

    def test_local_mode_selects_the_database_source(self, monkeypatch):
        monkeypatch.delenv("CONTACT_IDENTITY_SYSTEM", raising=False)
        from contact_manager.credentials import LocalAccessTokenSource, selected_source

        assert isinstance(selected_source(None), LocalAccessTokenSource)

    def test_the_identity_pool_is_read_at_verification_time(self):
        """The server's lifespan creates the pool after the factory runs."""
        from contact_manager.credentials import LocalAccessTokenSource, selected_source

        current = {"pool": None}
        source = selected_source(pool_provider=lambda: current["pool"])
        assert isinstance(source, LocalAccessTokenSource)
        assert source._pool() is None
        marker = object()
        current["pool"] = marker
        assert source._pool() is marker

    def test_an_unknown_identity_system_is_refused(self, monkeypatch):
        from rhosocial.activerecord.backend.errors import DatabaseError

        from contact_manager.config import (
            get_identity_system,
        )

        monkeypatch.setenv("CONTACT_IDENTITY_SYSTEM", "keycloak")
        with pytest.raises(DatabaseError, match="not a registered identity"):
            get_identity_system()


# ── Deployment boundary ──────────────────────────────────────────────────────


class TestDeploymentImports:
    """An ``agentplane`` deployment does not install the bundled identity app.

    ``db.py`` and ``credentials.py`` sit on the import path of every
    deployment, so a module-level ``rhosocial.user`` import would make the
    service unimportable without the identity package.  Only ``local`` mode
    needs it, and there it is imported inside the function that uses it.

    Parsed with ``ast`` rather than imported: the assertion is about what runs
    at import time, not about what a module happens to reference.
    """

    MODULES = ("credentials.py", "db.py")

    @staticmethod
    def _eager_imports(tree: ast.Module):
        """The imports that execute when the module is imported.

        Function bodies are deferred, and ``if TYPE_CHECKING:`` blocks never
        run, so both are pruned; anything else left at module scope is eager.
        """
        pending = list(tree.body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if (
                isinstance(node, ast.If)
                and isinstance(node.test, ast.Name)
                and node.test.id == "TYPE_CHECKING"
            ):
                continue
            if isinstance(node, ast.ImportFrom):
                yield node.module or ""
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.name
            pending.extend(ast.iter_child_nodes(node))

    @pytest.mark.parametrize("name", MODULES)
    def test_no_eager_identity_import(self, name):
        path = Path(__file__).resolve().parents[1] / "src" / "contact_manager" / name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        eager = [
            module
            for module in self._eager_imports(tree)
            if module == "rhosocial.user" or module.startswith("rhosocial.user.")
        ]
        assert eager == []
