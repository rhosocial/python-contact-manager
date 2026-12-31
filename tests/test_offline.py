"""Offline tests: no database needed.

Generated SQL, DDL rendering, validation, name normalisation and pinyin
derivation.  The isolation contract is asserted through generated SQL rather
than by observing results, because that checks the contract directly instead of
checking one instance of it.

Identity — sign-in, sessions, local tokens — is covered by ``test_identity.py``
over an in-memory SQLite store; this file stays about the address book and the
schema a deployment renders.
"""

from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError
from rhosocial.activerecord.backend.named_expression import resolve_named_expression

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
from contact_manager.models.impl.postgres import (
    DROP_ORDER,
    INDEX_EXPRESSIONS,
    TABLE_EXPRESSIONS,
    SchemaStatements,
)
from contact_manager.models.impl.postgres.migration import CreateSchema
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


def test_every_own_table_is_prefixed():
    """The prefix is what keeps this service's names disjoint in a shared schema."""
    for name in ALL_TABLES:
        assert name.startswith(TABLE_PREFIX), name


def test_table_and_model_agree():
    """A typo in one place would only surface as a missing relation at runtime."""
    assert Contact.table_name() == "cm_contacts"
    assert ContactPoint.table_name() == "cm_contact_points"


def test_the_identity_tables_are_the_library_s() -> None:
    """This service declares no account table of its own."""
    assert "cm_users" not in ALL_TABLES
    assert "cm_api_tokens" not in ALL_TABLES
    assert "cm_api_token_scopes" not in ALL_TABLES
    assert SchemaStatements.LIBRARY_TABLES == (
        "users",
        "user_infos",
        "password_auths",
        "local_tokens",
    )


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
    with as_user("7"):
        sql, params = Contact.query().to_sql()
    assert '"user_id" = %s' in sql
    assert "7" in params


def test_both_owned_tables_are_scoped(offline_backend, as_user):
    """The point table is where a missed filter would be least obvious."""
    with as_user("42"):
        assert '"user_id" = %s' in Contact.query().to_sql()[0]
        assert '"user_id" = %s' in ContactPoint.query().to_sql()[0]


def test_unscoped_drops_the_filter(offline_backend, as_user):
    with as_user("7"):
        assert '"user_id" = %s' not in Contact.unscoped().to_sql()[0]
        assert '"user_id" = %s' not in ContactPoint.unscoped().to_sql()[0]


def test_soft_delete_filter_is_applied(offline_backend, as_user):
    with as_user("7"):
        assert '"deleted_at" IS NULL' in Contact.query().to_sql()[0]


# ── DDL ──────────────────────────────────────────────────────────────────────


def _ddl(offline_backend, table: str) -> str:
    return next(
        factory(offline_backend.dialect).to_sql()[0]
        for name, factory in TABLE_EXPRESSIONS
        if name == table
    )


def test_contacts_ddl(offline_backend):
    sql = _ddl(offline_backend, "cm_contacts")
    assert '"name_normalized" VARCHAR(100) NOT NULL' in sql
    assert '"name_pinyin" VARCHAR(200) NOT NULL' in sql
    assert '"birthday" DATE' in sql
    assert '"deleted_at"' in sql
    # The row owner is text with no foreign key: identity is the caller's
    # opaque key, and the local account store is a standalone-mode detail.
    assert '"user_id" TEXT NOT NULL' in sql
    assert "REFERENCES" not in sql


def test_contacts_has_no_unique_constraint(offline_backend):
    """Duplicate names are legitimate, so no UNIQUE may appear on the table."""
    assert "UNIQUE" not in _ddl(offline_backend, "cm_contacts").upper()


def test_contact_points_cascade_from_contacts(offline_backend):
    """A point is a child of its contact and has no meaning without it.  Its
    ``user_id`` carries **no** foreign key: the owner is the caller's opaque
    key, and a console deployment has no local account row to point at."""
    sql = _ddl(offline_backend, "cm_contact_points")
    assert 'REFERENCES "cm_contacts"("id") ON DELETE CASCADE' in sql
    assert '"users"' not in sql


def test_named_queries_resolve_by_their_dotted_name(offline_backend):
    """The CLI addresses these by name; the tests must render the same objects."""
    for _name, factory in TABLE_EXPRESSIONS:
        statement = resolve_named_expression(
            f"{factory.__module__}.{factory.__qualname__}", offline_backend.dialect
        )
        assert statement.to_sql() == factory(offline_backend.dialect).to_sql()


def test_the_migration_applies_the_ordered_plan(offline_backend):
    """Provisioning is the ordered plan, not a second copy of the schema."""
    applied: list = []

    class _ApplyRecorder:
        dialect = offline_backend.dialect

        def apply(self, expressions) -> None:
            applied.extend(expressions)

    CreateSchema().up(_ApplyRecorder())
    plan = SchemaStatements(offline_backend.dialect, CreateSchema.schema_name())
    assert len(applied) == len(plan.create())
    assert all(statement.to_sql()[0] for statement in applied)


# ── Name normalisation ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("张三", "张三"),
        ("张 三", "张三"),
        ("张　三", "张三"),          # ideographic space
        ("  Alice   Wang  ", "alicewang"),
        ("ALICE", "alice"),
        ("Ａｌｉｃｅ", "alice"),      # full-width latin folds to ASCII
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
    with as_user("1"):
        c = Contact(name="张 三")
        data = c._prepare_save_data()
    assert data["name_normalized"] == "张三"
    assert data["name_pinyin"] == "zhangsan zs"
    assert data["user_id"] == "1"


def test_rename_recomputes_both_derived_columns(offline_backend, as_user):
    """The whole reason the derivation is a save hook, not a validator."""
    with as_user("1"):
        c = _persisted(Contact(name="张三"))
        c.name = "李四"
        data = c._prepare_save_data()
    assert data["name_normalized"] == "李四"
    assert data["name_pinyin"] == "lisi ls"


def test_update_without_a_name_does_not_recompute(offline_backend, as_user):
    """An UPDATE payload holds only dirty fields, so this needs no is_new check."""
    with as_user("1"):
        c = _persisted(Contact(name="张三", company="Acme"))
        c.company = "Other"
        data = c._prepare_save_data()
    assert "name_pinyin" not in data
    assert data["company"] == "Other"


def test_tags_are_serialised_to_json(offline_backend, as_user):
    with as_user("1"):
        data = Contact(name="x", tags=["a", "b"])._prepare_save_data()
    assert data["tags"] == '["a", "b"]'


def test_every_prepare_hook_runs(offline_backend, as_user):
    """Three mixins compose because the framework walks the whole MRO."""
    with as_user("1"):
        data = Contact(name="张三", tags=["t"])._prepare_save_data()
    assert data["user_id"] == "1"                      # UserOwnedMixin
    assert data["name_pinyin"] == "zhangsan zs"      # SearchableNameMixin
    assert data["tags"] == '["t"]'                   # JsonbListMixin


# ── Scopes ───────────────────────────────────────────────────────────────────


def test_scope_vocabulary_is_closed():
    assert SCOPES == ("contact.contacts:read", "contact.contacts:write")


def test_scope_validation_refuses_an_unknown_name():
    from contact_manager.models import ScopeVocabulary

    with pytest.raises(ValueError, match="unknown scope"):
        ScopeVocabulary.validate(["contacts:admin"])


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
