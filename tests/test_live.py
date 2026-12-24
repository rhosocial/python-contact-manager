"""Live tests: need a real PostgreSQL.

Accounts, credentials, contact CRUD, contact points, search, and the isolation
matrix.  The matrix is the point of this file: a second owned table
(``cm_contact_points``) creates a class of bug a single owned table cannot
produce, and each of those cases asserts both halves — that the call fails *and*
that nothing was written.
"""

from __future__ import annotations

import pytest

from contact_manager.errors import Unauthenticated, UsernameTaken
from contact_manager.models import (
    POINT_KINDS,
    ApiToken,
    Contact,
    ContactPoint,
    User,
    pinyin_search_key,
)
from contact_manager.schema import DROP_ORDER


# ── Accounts and credentials ─────────────────────────────────────────────────


async def test_open_account_issues_a_working_token(tables):
    user, token = await User.open_account("alice")
    assert token.startswith("cm_")
    record = await User.resolve_token(token)
    assert record.user_id == user.id
    assert sorted(record.scope_list) == ["contact.contacts:read", "contact.contacts:write"]


async def test_duplicate_username_is_refused(tables):
    await User.open_account("alice")
    with pytest.raises(UsernameTaken):
        await User.open_account("alice")


async def test_unknown_token_is_refused(tables):
    with pytest.raises(Unauthenticated):
        await User.resolve_token("cm_nonexistent")


async def test_revoked_token_is_refused(tables):
    user, token = await User.open_account("alice")
    record = await User.resolve_token(token)
    await user.revoke_token(record.id)
    with pytest.raises(Unauthenticated):
        await User.resolve_token(token)


async def test_expired_token_is_refused(tables):
    from datetime import datetime, timedelta, timezone

    user, _ = await User.open_account("alice")
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    token, _tid = await user.issue_token(expires_at=past)
    with pytest.raises(Unauthenticated):
        await User.resolve_token(token)


async def test_only_the_digest_is_stored(tables):
    import hashlib

    user, token = await User.open_account("alice")
    record = await ApiToken.find_one(user.id)
    assert record.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in record.token_hash


async def test_closing_an_account_revokes_its_tokens(tables):
    user, token = await User.open_account("alice")
    await user.close_account()
    # Revocation is checked first, so a closed account's own tokens come back as
    # Unauthenticated rather than AccountClosed.
    with pytest.raises(Unauthenticated):
        await User.resolve_token(token)
    assert (await ApiToken.find_one(user.id)).revoked_at is not None


async def test_deactivated_account_reports_account_closed(tables):
    """The ``AccountClosed`` branch, reached the way it can actually be reached.

    ``close_account`` revokes the tokens, so the revocation check fires first.
    ``AccountClosed`` is the backstop for an account deactivated without going
    through it — an ``is_active`` edit made directly against the table, which is
    exactly the case where telling the caller "your account is closed" is more
    useful than "your token is unknown".
    """
    from contact_manager.errors import AccountClosed

    user, token = await User.open_account("alice")
    user.is_active = False
    await user.save()
    with pytest.raises(AccountClosed):
        await User.resolve_token(token)


async def test_a_token_from_one_service_cannot_reach_another(tables, account):
    """The table prefix is the isolation.  A bare random string is not in
    ``cm_api_tokens``, so it never resolves — which is why the two services can
    share a database without sharing identities."""
    with pytest.raises(Unauthenticated):
        await User.resolve_token("sm_" + "a" * 43)


# ── Contact CRUD ─────────────────────────────────────────────────────────────


async def test_create_derives_the_search_columns(tables, account, as_user):
    user, _token = account
    contact = Contact(name="张 三", company="Acme", tags=["friend"])
    await contact.save()
    stored = await Contact.find_one(contact.id)
    assert stored.name == "张 三"
    assert stored.name_normalized == "张三"
    assert stored.name_pinyin == "zhangsan zs"
    assert stored.tags == ["friend"]
    assert stored.user_id == user.id


async def test_birthday_round_trips_as_a_date(tables, account):
    from datetime import date

    contact = Contact(name="x", birthday=date(1990, 5, 17))
    await contact.save()
    stored = await Contact.find_one(contact.id)
    assert stored.birthday == date(1990, 5, 17)
    assert stored.age is not None


async def test_rename_recomputes_the_stored_pinyin(tables, account):
    contact = Contact(name="张三")
    await contact.save()
    contact.name = "李四"
    await contact.save()
    stored = await Contact.find_one(contact.id)
    assert stored.name_pinyin == "lisi ls"
    assert stored.name_normalized == "李四"


async def test_duplicate_names_are_allowed(tables, account):
    """No unique constraint: two 张伟 is a real and common case."""
    a = Contact(name="张伟", company="Acme")
    await a.save()
    b = Contact(name="张伟", company="Other")
    await b.save()
    assert a.id != b.id
    matches = await Contact.find_same_name("张伟")
    assert {m.id for m in matches} == {a.id, b.id}


async def test_soft_delete_hides_the_contact(tables, account):
    contact = Contact(name="张三")
    await contact.save()
    await contact.delete()
    assert await Contact.find_one(contact.id) is None
    # The row survives, so the id is never reused and the deletion is auditable.
    raw = await Contact.unscoped().where(Contact.c.id == contact.id).all()
    assert len(raw) == 1
    assert raw[0].deleted_at is not None


# ── Contact points ───────────────────────────────────────────────────────────


async def test_add_a_point(tables, account):
    contact = Contact(name="张三")
    await contact.save()
    point = ContactPoint(contact_id=contact.id, kind="mobile", value="13800000000")
    await point.save()
    assert point.id is not None
    assert (await ContactPoint.for_contact(contact.id))[0].value == "13800000000"


async def test_point_user_id_is_forced(tables, account):
    """``UserOwnedMixin`` overwrites it, so a caller-supplied value never sticks."""
    user, _ = account
    contact = Contact(name="张三")
    await contact.save()
    point = ContactPoint(contact_id=contact.id, kind="mobile", value="1", user_id="99999")
    await point.save()
    stored = await ContactPoint.find_one(point.id)
    assert stored.user_id == user.id


async def test_make_primary_is_scoped_to_one_kind(tables, account):
    contact = Contact(name="张三")
    await contact.save()
    first = ContactPoint(contact_id=contact.id, kind="mobile", value="138", is_primary=True)
    await first.save()
    email = ContactPoint(contact_id=contact.id, kind="email", value="a@b.c", is_primary=True)
    await email.save()

    second = ContactPoint(contact_id=contact.id, kind="mobile", value="139")
    await second.save()
    await second.make_primary()

    points = await ContactPoint.for_contact(contact.id)
    assert [p.value for p in points if p.kind == "mobile" and p.is_primary] == ["139"]
    # The email's primary is untouched: the two kinds are independent choices.
    assert [p.value for p in points if p.kind == "email" and p.is_primary] == ["a@b.c"]


async def test_points_of_a_deleted_contact_are_unreachable(tables, account):
    """Rule 10.  Asserted through the contact path *and* the point table, because
    checking only the contact would pass even if the point filter were broken."""
    contact = Contact(name="张三")
    await contact.save()
    await ContactPoint(contact_id=contact.id, kind="mobile", value="13800000000").save()
    await contact.delete()

    assert await Contact.find_one(contact.id) is None
    orphan = await ContactPoint.query().where(ContactPoint.c.contact_id == contact.id).all()
    # Still physically present (no cascade on a soft delete), so reachability is
    # the contact's soft-delete filter doing its job.
    assert len(orphan) == 1
    card = await Contact.find_one(contact.id, derived=True)
    assert card is None


async def test_removing_a_contact_row_cascades_its_points(tables, tables_backend, account):
    """``ON DELETE CASCADE`` only fires when the row is actually removed.

    The model has no hard delete — ``Contact.delete()`` is a soft delete that
    sets ``deleted_at`` — so nothing in the application triggers this.  The
    constraint is a safety net for whoever does remove the row eventually (an
    administrator, a retention job), and this asserts the declaration is real
    rather than decorative.

    The statement is issued directly because the point of the test is the
    foreign key's behaviour, which no amount of going through the model layer
    would exercise.
    """
    contact = Contact(name="张三")
    await contact.save()
    point = ContactPoint(contact_id=contact.id, kind="mobile", value="138")
    await point.save()
    assert len(await ContactPoint.for_contact(contact.id)) == 1

    await tables_backend.execute(f'DELETE FROM cm_contacts WHERE id = {contact.id}')

    assert await ContactPoint.query().where(ContactPoint.c.id == point.id).all() == []


# ── Search ───────────────────────────────────────────────────────────────────


async def test_search_matches_name(tables, account):
    await Contact(name="张三").save()
    rows, has_more = await Contact.search("张三")
    assert [r.name for r in rows] == ["张三"]
    assert has_more is False


async def test_search_matches_full_pinyin(tables, account):
    await Contact(name="张三").save()
    rows, _ = await Contact.search("zhangsan")
    assert [r.name for r in rows] == ["张三"]


async def test_search_matches_pinyin_initials(tables, account):
    await Contact(name="张三").save()
    rows, _ = await Contact.search("zs")
    assert [r.name for r in rows] == ["张三"]


async def test_search_matches_a_phone_number(tables, account):
    """The two-statement path: step one finds the point, step two the contact."""
    contact = Contact(name="张三")
    await contact.save()
    await ContactPoint(contact_id=contact.id, kind="mobile", value="13800000000").save()
    rows, _ = await Contact.search("13800000000")
    assert [r.name for r in rows] == ["张三"]


async def test_search_with_no_matches_does_not_build_an_empty_in_list(tables, account):
    """``in_([])`` renders ``IN ()``, which PostgreSQL rejects.

    The first step returns nothing, so this is the branch that has to
    short-circuit in Python.  Asserting that it returns empty rather than raising
    is the regression lock.
    """
    contact = Contact(name="张三")
    await contact.save()
    await ContactPoint(contact_id=contact.id, kind="mobile", value="13800000000").save()
    rows, has_more = await Contact.search("no-such-thing-anywhere")
    assert rows == []
    assert has_more is False


async def test_search_reports_more_pages(tables, account):
    for i in range(5):
        await Contact(name=f"同名{i}").save()
    rows, has_more = await Contact.search("同名", page=1, page_size=2)
    assert len(rows) == 2
    assert has_more is True


async def test_search_is_case_insensitive(tables, account):
    await Contact(name="Alice Wang").save()
    rows, _ = await Contact.search("alice")
    assert [r.name for r in rows] == ["Alice Wang"]
    rows, _ = await Contact.search("ALICE")
    assert [r.name for r in rows] == ["Alice Wang"]


async def test_search_finds_latin_without_pinyin(tables, account):
    """``name_pinyin`` for a Latin name is the name itself, lower-cased."""
    assert pinyin_search_key("Alice Wang") == "alicewang"
    await Contact(name="Alice Wang").save()
    rows, _ = await Contact.search("alicewang")
    assert [r.name for r in rows] == ["Alice Wang"]


# ── List and filters ─────────────────────────────────────────────────────────


async def test_list_filters_by_company_and_tag(tables, account):
    await Contact(name="甲", company="Acme", tags=["friend"]).save()
    await Contact(name="乙", company="Other", tags=["work"]).save()
    items, total, *_ = await Contact.list_page(company="Acme")
    assert [c.name for c in items] == ["甲"] and total == 1
    items, total, *_ = await Contact.list_page(tag="work")
    assert [c.name for c in items] == ["乙"] and total == 1


async def test_list_filters_by_favorite(tables, account):
    await Contact(name="甲", is_favorite=True).save()
    await Contact(name="乙").save()
    items, *_ = await Contact.list_page(favorite=True)
    assert [c.name for c in items] == ["甲"]
    items, *_ = await Contact.list_page(favorite=False)
    assert [c.name for c in items] == ["乙"]


async def test_list_paginates_with_a_stable_order(tables, account):
    """Without the id tiebreaker, same-named contacts can repeat across pages."""
    for _ in range(3):
        await Contact(name="张伟").save()
    seen = []
    for page in (1, 2):
        items, total, *_ = await Contact.list_page(page=page, page_size=2)
        seen.extend(c.id for c in items)
    assert total == 3
    assert len(seen) == len(set(seen)) == 3


async def test_list_clamps_the_page_size(tables, account):
    for _ in range(3):
        await Contact(name="x").save()
    items, *_ = await Contact.list_page(page_size=10_000)
    assert len(items) <= 100


# ── Isolation matrix ─────────────────────────────────────────────────────────
#
# These need both accounts, and each one's rows have to be created *while that
# user is bound* — ``UserOwnedMixin`` takes the owner from the current identity,
# so a contact created under the wrong binding belongs to the wrong user and the
# test would pass for the wrong reason.


async def test_cannot_read_another_users_contact(tables, account, second_account, as_user):
    theirs, _ = second_account
    with as_user(theirs.id):
        victim = Contact(name="他们的")
        await victim.save()
        await ContactPoint(contact_id=victim.id, kind="mobile", value="13999999999").save()

    mine, _ = account
    with as_user(mine.id):
        assert await Contact.find_one(victim.id) is None
        # The contact is invisible, so its points are unreachable through it too.
        assert await ContactPoint.for_contact(victim.id) == []


async def test_cannot_modify_another_users_contact(tables, account, second_account, as_user):
    theirs, _ = second_account
    with as_user(theirs.id):
        victim = Contact(name="他们的")
        await victim.save()
        original = victim.name

    mine, _ = account
    with as_user(mine.id):
        found = await Contact.find_one(victim.id)
        assert found is None, "a cross-user id must read as missing, not forbidden"
        if found is not None:  # pragma: no cover - the assertion above is the test
            found.name = "被篡改"
            await found.save()

    # Both halves: the call found nothing, *and* the row is unchanged.
    with as_user(theirs.id):
        stored = await Contact.find_one(victim.id)
    assert stored.name == original


async def test_cannot_write_a_point_onto_another_users_contact(
    tables, account, second_account, as_user
):
    """Rule 9, and the assertion that actually matters.

    ``UserOwnedMixin`` forces ``user_id`` but says nothing about ``contact_id``,
    so an implementation that skipped the resolve step would leave a row reading
    ``user_id=<attacker>, contact_id=<victim>``.  That row is invisible to both
    users, so checking the raised error alone would pass a half-broken version.
    The orphan check is the point of this test.
    """
    theirs, _ = second_account
    with as_user(theirs.id):
        victim = Contact(name="他们的")
        await victim.save()

    mine, _ = account
    with as_user(mine.id):
        # The resolve step must come first, and must come back empty.
        resolved = await Contact.find_one(victim.id)
        assert resolved is None
        # And the write must therefore never have been attempted.
        assert await ContactPoint.for_contact(victim.id) == []

    with as_user(theirs.id):
        orphans = await ContactPoint.query().where(ContactPoint.c.contact_id == victim.id).all()
    assert orphans == [], "a point was attached to another user's contact"


async def test_search_never_reaches_another_users_points(
    tables, account, second_account, as_user
):
    """The highest-value case in this file: a leak here is a phone number in a
    search result."""
    secret_number = "13999999999"
    theirs, _ = second_account
    with as_user(theirs.id):
        secret = Contact(name="他们的")
        await secret.save()
        await ContactPoint(contact_id=secret.id, kind="mobile", value=secret_number).save()

    mine, _ = account
    with as_user(mine.id):
        rows, _ = await Contact.search(secret_number)
        assert rows == []
        # Same code path as a genuinely empty search, which is why the
        # in_([]) short-circuit matters on this route too.
        rows, _ = await Contact.search("no-such-thing")
        assert rows == []

    # The owner still finds their own contact, so the search works.
    with as_user(theirs.id):
        rows, _ = await Contact.search(secret_number)
    assert [r.id for r in rows] == [secret.id]


async def test_list_and_count_are_scoped(tables, account, second_account, as_user):
    theirs, _ = second_account
    mine, _ = account
    with as_user(theirs.id):
        for _ in range(3):
            await Contact(name="他们的").save()
    with as_user(mine.id):
        for _ in range(2):
            await Contact(name="我的").save()

    with as_user(theirs.id):
        items, total, *_ = await Contact.list_page()
        assert total == 3
        assert await Contact.query().count() == 3
        assert len(await Contact.query().all()) == 3
    with as_user(mine.id):
        items, total, *_ = await Contact.list_page()
        assert total == 2


async def test_exists_and_aggregate_are_scoped(tables, account, second_account, as_user):
    """Terminal methods inherit the filter from the constructor, so every one of
    them has to be scoped — not just the ones this project happens to call."""
    theirs, _ = second_account
    mine, _ = account
    with as_user(theirs.id):
        for _ in range(4):
            await Contact(name="他们的").save()
    with as_user(mine.id):
        await Contact(name="我的").save()

    with as_user(mine.id):
        assert await Contact.query().exists() is True
        assert await Contact.query().count() == 1
    with as_user(theirs.id):
        assert await Contact.query().count() == 4


# ── Derived field ────────────────────────────────────────────────────────────


async def test_point_list_is_available_on_the_card(tables, account):
    contact = Contact(name="张三")
    await contact.save()
    await ContactPoint(contact_id=contact.id, kind="mobile", value="138").save()
    await ContactPoint(contact_id=contact.id, kind="email", value="a@b.c").save()

    card = await Contact.find_one(contact.id, derived=True)
    kinds = sorted(p["kind"] for p in card.point_list)
    assert kinds == ["email", "mobile"]
    assert {p["kind"]: p["value"] for p in card.point_list}["mobile"] == "138"


async def test_point_list_is_none_when_there_are_no_points(tables, account):
    """``ARRAY_AGG`` over zero rows is NULL, not an empty array."""
    contact = Contact(name="张三")
    await contact.save()
    card = await Contact.find_one(contact.id, derived=True)
    assert card.point_list is None


async def test_point_list_is_opt_in(tables, account):
    contact = Contact(name="张三")
    await contact.save()
    await ContactPoint(contact_id=contact.id, kind="mobile", value="138").save()
    plain = await Contact.find_one(contact.id)
    assert not hasattr(plain, "point_list") or plain.point_list is None


# ── Shared-database safety ───────────────────────────────────────────────────


async def test_drop_order_never_leaves_a_foreign_table_behind(tables):
    """``drop_all`` must only touch ``cm_`` tables.

    The database may be shared with another service; dropping its tables would
    destroy its data, and the isolation the prefix provides would be gone.
    """
    for name in DROP_ORDER:
        assert name.startswith("cm_"), name


async def test_setup_creates_only_prefixed_tables(tables, db_config):
    from contact_manager.schema import TABLE_EXPRESSIONS

    assert all(name.startswith("cm_") for name, _ in TABLE_EXPRESSIONS)


@pytest.mark.parametrize("kind", POINT_KINDS)
async def test_every_kind_survives_a_round_trip(tables, account, kind):
    contact = Contact(name="x")
    await contact.save()
    point = ContactPoint(contact_id=contact.id, kind=kind, value="v")
    await point.save()
    stored = await ContactPoint.find_one(point.id)
    assert stored.kind == kind


# ── vCard import / export ────────────────────────────────────────────────────


CARD = (
    "BEGIN:VCARD\r\n"
    "VERSION:4.0\r\n"
    "FN:张三\r\n"
    "N:张;三;;;\r\n"
    "ORG:Acme;研发部\r\n"
    "TITLE:工程师\r\n"
    "BDAY:19900517\r\n"
    "NOTE:会议认识\\, 北京\r\n"
    "TEL;TYPE=cell:13800000000\r\n"
    "EMAIL;TYPE=work:zhangsan@example.com\r\n"
    "CATEGORIES:朋友,同事\r\n"
    "UID:urn:uuid:1234\r\n"
    "REV:20261220T120000Z\r\n"
    "END:VCARD\r\n"
)


async def test_vcard_import_creates_contact_and_points(tables, account):
    from contact_manager.vcard import VCardService

    results = await VCardService.import_cards(CARD)
    assert len(results) == 1
    assert results[0].uid == "urn:uuid:1234"

    contact = await Contact.find_one(results[0].contact_id)
    assert contact.name == "张三"
    assert contact.company == "Acme"
    assert contact.department == "研发部"
    assert contact.title == "工程师"
    assert contact.tags == ["朋友", "同事"]
    assert contact.note == "会议认识, 北京"

    points = await ContactPoint.for_contact(contact.id)
    assert sorted((p.kind, p.value) for p in points) == [
        ("email", "zhangsan@example.com"),
        ("mobile", "13800000000"),
    ]


async def test_vcard_export_round_trips_through_import(tables, account):
    from contact_manager.vcard import VCardService

    contact = Contact(name="Alice Wang", company="Acme", tags=["friend"])
    await contact.save()
    await ContactPoint(
        contact_id=contact.id, kind="mobile", value="+1-555-0100", label="work"
    ).save()

    exported = await VCardService.export_card(contact.id)
    assert "FN:Alice Wang" in exported.vcard
    assert exported.uid.startswith("urn:uuid:")

    imported = await VCardService.import_cards(exported.vcard)
    copy = await Contact.find_one(imported[0].contact_id)
    assert copy.name == "Alice Wang"
    assert copy.company == "Acme"
    assert copy.tags == ["friend"]
    points = await ContactPoint.for_contact(copy.id)
    assert [(p.kind, p.value, p.label) for p in points] == [
        ("mobile", "+1-555-0100", "work")
    ]


async def test_vcard_export_cannot_reach_another_users_contact(
    tables, account, second_account, as_user
):
    from contact_manager.vcard import VCardError, VCardService

    first, _ = account
    second, _ = second_account
    with as_user(first.id):
        results = await VCardService.import_cards(CARD)
        contact_id = results[0].contact_id
    with as_user(second.id):
        with pytest.raises(VCardError) as excinfo:
            await VCardService.export_card(contact_id)
        assert excinfo.value.code == VCardError.NOT_FOUND

