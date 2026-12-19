# tests/test_vcard.py
"""Offline tests for RFC 6350 vCard 4.0 interoperability.

No database: the codec is pure text, and the mapper only builds in-memory
Contact / ContactPoint values.  What is asserted here is the wire format itself
(escaping, folding, structured values) plus the mapping contract -- the parts a
live test could not check more directly.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from contact_manager.models import Contact, ContactPoint
from contact_manager.vcard import (
    ContactVCardMapper,
    StructuredAddress,
    StructuredName,
    VCard,
    VCardDate,
    VCardError,
    VCardProperty,
    VCardText,
)

SIMPLE_CARD = """BEGIN:VCARD
VERSION:4.0
FN:Alice Wang
N:Wang;Alice;;;
TEL;TYPE=cell:+1-555-0100
EMAIL;TYPE=work:alice@example.com
IMPP:xmpp:alice@example.com
ADR;TYPE=home:;;123 Main St;Springfield;IL;62704;USA
CATEGORIES:friend,work
UID:urn:uuid:4fbe8971-0bc3-424c-9c26-36c3e1eff6b1
REV:20261220T120000Z
END:VCARD
"""

MULTI_POINT_CARD = """BEGIN:VCARD
VERSION:4.0
FN:Alice Wang
TEL;TYPE=cell,work:+1-555-0100
TEL;TYPE=voice:+1-555-0101
TEL;TYPE=fax:+1-555-0102
EMAIL;TYPE=work:alice@example.com
EMAIL:alice@example.org
IMPP:xmpp:alice@example.com
END:VCARD
"""


# ── Escaping ────────────────────────────────────────────────────────────────


class TestEscaping:
    @pytest.mark.parametrize(
        "raw",
        [
            "plain",
            "a;b",
            "a,b",
            "a\\b",
            "line\nbreak",
            "colon:here",
            "张三;北京,中国\\",
            "",
        ],
    )
    def test_escape_round_trips(self, raw):
        assert VCardText.unescape(VCardText.escape(raw)) == raw

    def test_unescape_accepts_the_legacy_colon_escape(self):
        assert VCardText.unescape(r"a\:b") == "a:b"

    def test_unescape_keeps_a_trailing_backslash(self):
        assert VCardText.unescape("abc\\") == "abc\\"

    def test_unescape_of_an_unknown_escape_drops_the_backslash(self):
        assert VCardText.unescape(r"a\qb") == "aqb"

    def test_split_ignores_escaped_separators(self):
        assert VCardText.split(r"a\;b;c", ";") == [r"a\;b", "c"]
        assert VCardText.split(r"a\,b,c", ",") == [r"a\,b", "c"]

    def test_parameter_values_are_quoted_when_they_need_it(self):
        assert VCardText.encode_param("work") == "work"
        assert VCardText.encode_param("a,b") == '"a,b"'
        assert VCardText.decode_param('"a,b"') == "a,b"

    def test_parameter_carets_round_trip(self):
        raw = 'a^b"c\nd'
        assert VCardText.decode_param(VCardText.encode_param(raw)) == raw


# ── Folding ────────────────────────────────────────────────────────────────


class TestFolding:
    def test_short_line_is_untouched(self):
        line = "FN:Alice"
        assert VCardText.fold(line) == line

    def test_long_line_folds_at_the_octet_limit(self):
        line = "NOTE:" + "x" * 200
        physical = VCardText.fold(line).split("\r\n")
        assert len(physical) > 1
        assert all(len(part.encode("utf-8")) <= 75 for part in physical)
        assert physical[0].startswith("NOTE:")
        assert all(part.startswith(" ") for part in physical[1:])

    def test_unicode_is_never_split_mid_character(self):
        line = "FN:" + "张三" * 60
        folded = VCardText.fold(line)
        for part in folded.split("\r\n"):
            part.encode("utf-8").decode("utf-8")
            assert len(part.encode("utf-8")) <= 75
        assert VCardText.unfold(folded)[0] == line

    def test_unfold_restores_the_logical_line(self):
        text = "FN:Alice\r\n  Wang\r\nTEL:1\r\n"
        assert VCardText.unfold(text) == ["FN:Alice Wang", "TEL:1", ""]

    def test_unfold_accepts_lf(self):
        assert VCardText.unfold("FN:A\n  B\n")[0] == "FN:A B"


# ── Properties ────────────────────────────────────────────────────────────


class TestProperty:
    def test_group_prefix_is_kept(self):
        prop = VCardProperty.parse_line("item1.TEL;TYPE=cell:+1")
        assert prop.group == "item1"
        assert prop.name == "TEL"

    def test_quoted_parameter_may_contain_separators(self):
        prop = VCardProperty.parse_line('TEL;TYPE="work,voice":+1')
        assert prop.param("TYPE") == ["work,voice"]

    def test_bare_parameter_is_a_type(self):
        prop = VCardProperty.parse_line("TEL;HOME;VOICE:+1")
        assert prop.param("TYPE") == ["HOME", "VOICE"]

    def test_caret_encoded_parameter_is_decoded(self):
        prop = VCardProperty.parse_line("NOTE;LABEL=\"a^'b\":x")
        assert prop.param("LABEL") == ['a"b']

    def test_value_may_contain_a_colon(self):
        prop = VCardProperty.parse_line("URL:https://example.com:8443/x")
        assert prop.value == "https://example.com:8443/x"

    def test_line_round_trips(self):
        line = "TEL;PREF=1;TYPE=cell:+1-555"
        assert VCardProperty.parse_line(line).to_line() == line

    def test_line_without_a_value_is_rejected(self):
        with pytest.raises(VCardError):
            VCardProperty.parse_line("TEL;TYPE=cell")


# ── Cards ─────────────────────────────────────────────────────────────────


class TestCard:
    def test_parses_a_complete_card(self):
        card = VCard.parse(SIMPLE_CARD)
        assert card.get("FN").text() == "Alice Wang"
        assert card.get("VERSION").text() == "4.0"
        assert len(card.all("TEL")) == 1
        assert card.get("UID").text().startswith("urn:uuid:")

    def test_rejects_version_3(self):
        with pytest.raises(VCardError):
            VCard.parse("BEGIN:VCARD\nVERSION:3.0\nFN:A\nEND:VCARD\n")

    def test_requires_version(self):
        with pytest.raises(VCardError):
            VCard.parse("BEGIN:VCARD\nFN:A\nEND:VCARD\n")

    def test_requires_end(self):
        with pytest.raises(VCardError):
            VCard.parse("BEGIN:VCARD\nVERSION:4.0\nFN:A\n")

    def test_property_outside_a_card_is_rejected(self):
        with pytest.raises(VCardError):
            VCard.parse("FN:A\nBEGIN:VCARD\nVERSION:4.0\nEND:VCARD\n")

    def test_accepts_lf_only(self):
        card = VCard.parse("BEGIN:VCARD\nVERSION:4.0\nFN:A\nEND:VCARD\n")
        assert card.get("FN").text() == "A"

    def test_accepts_a_utf8_bom(self):
        card = VCard.parse("\ufeffBEGIN:VCARD\r\nVERSION:4.0\r\nFN:A\r\nEND:VCARD\r\n")
        assert card.get("FN").text() == "A"

    def test_parses_multiple_cards(self):
        assert len(VCard.parse_many(SIMPLE_CARD + MULTI_POINT_CARD)) == 2

    def test_parse_requires_exactly_one(self):
        with pytest.raises(VCardError):
            VCard.parse(SIMPLE_CARD + SIMPLE_CARD)

    def test_serialises_crlf_and_folds(self):
        card = VCard()
        card.add(VCardProperty("FN", "x" * 100))
        text = card.to_text()
        assert text.startswith("BEGIN:VCARD\r\n")
        assert "\r\nVERSION:4.0\r\n" in text
        assert text.endswith("END:VCARD\r\n")
        assert all(len(line.encode()) <= 75 for line in text.split("\r\n") if line)

    def test_round_trip_preserves_every_property(self):
        original = VCard.parse(SIMPLE_CARD)
        reparsed = VCard.parse(original.to_text())
        assert [prop.to_line() for prop in original.properties] == [
            prop.to_line() for prop in reparsed.properties
        ]

    def test_parses_folded_input(self):
        text = (
            "BEGIN:VCARD\r\n"
            "VERSION:4.0\r\n"
            "FN:Alice Wang\r\n"
            "NOTE:A note long enough that it has to be folded by the sender an\r\n"
            " d continues here\r\n"
            "TEL;TYPE=cell:+1-555-0100\r\n"
            "END:VCARD\r\n"
        )
        card = VCard.parse(text)
        assert card.get("NOTE").text() == (
            "A note long enough that it has to be folded by the sender "
            "and continues here"
        )
        assert card.get("TEL").text() == "+1-555-0100"

    def test_parses_folded_unicode_input(self):
        name = "张三" * 30
        folded = VCardText.fold("FN:" + name)
        card = VCard.parse(
            "BEGIN:VCARD\r\nVERSION:4.0\r\n" + folded + "\r\nEND:VCARD\r\n"
        )
        assert card.get("FN").text() == name


# ── Structured values ─────────────────────────────────────────────────────


class TestStructuredValues:
    def test_n_components_are_in_rfc_order(self):
        prop = VCardProperty.parse_line("N:Stevenson;John;Philip,Paul;Dr.;Jr.,M.D.")
        name = StructuredName.from_property(prop)
        assert name.family == "Stevenson"
        assert name.given == "John"
        assert name.additional == "Philip,Paul"
        assert name.prefix == "Dr."
        assert name.suffix == "Jr.,M.D."

    def test_n_round_trips(self):
        name = StructuredName(family="张", given="三")
        assert StructuredName.from_property(name.to_property()) == name

    def test_n_display_name_is_family_first_for_cjk(self):
        assert StructuredName(family="张", given="三").display_name() == "张 三"

    def test_n_display_name_is_given_first_otherwise(self):
        name = StructuredName(family="Wang", given="Alice", prefix="Ms.")
        assert name.display_name() == "Ms. Alice Wang"

    def test_adr_components_are_in_rfc_order(self):
        prop = VCardProperty.parse_line(
            "ADR;TYPE=home:PO Box 1;Suite 2;123 Main St;Springfield;IL;62704;USA"
        )
        address = StructuredAddress.from_property(prop)
        assert address.post_office_box == "PO Box 1"
        assert address.extended == "Suite 2"
        assert address.street == "123 Main St"
        assert address.locality == "Springfield"
        assert address.region == "IL"
        assert address.postal_code == "62704"
        assert address.country == "USA"

    def test_stored_address_round_trips(self):
        address = StructuredAddress(
            street="123 Main St", locality="Springfield", country="USA"
        )
        assert StructuredAddress.from_stored(address.to_stored()) == address

    def test_plain_address_is_read_as_a_street(self):
        address = StructuredAddress.from_stored("123 Main St, Springfield")
        assert address.street == "123 Main St, Springfield"
        assert address.locality == ""

    def test_address_display_is_one_line(self):
        address = StructuredAddress(
            street="123 Main St", locality="Springfield", postal_code="62704"
        )
        assert address.display() == "123 Main St, Springfield, 62704"

    def test_date_parses_basic_and_extended_forms(self):
        assert VCardDate.parse_date("19900517") == date(1990, 5, 17)
        assert VCardDate.parse_date("1990-05-17") == date(1990, 5, 17)

    def test_date_without_a_year_is_absent(self):
        assert VCardDate.parse_date("--0517") is None

    def test_timestamp_round_trips(self):
        stamp = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        assert VCardDate.parse_timestamp(VCardDate.format_timestamp(stamp)) == stamp


# ── Mapping onto Contact / ContactPoint ──────────────────────────────────


class TestMapping:
    def test_repeatable_points_become_one_point_each(self):
        mapped = ContactVCardMapper.from_card(VCard.parse(MULTI_POINT_CARD))
        pairs = [(point.kind, point.value) for point in mapped.points]
        assert pairs == [
            ("mobile", "+1-555-0100"),
            ("phone", "+1-555-0101"),
            ("fax", "+1-555-0102"),
            ("email", "alice@example.com"),
            ("email", "alice@example.org"),
            ("im", "xmpp:alice@example.com"),
        ]

    def test_type_parameters_become_labels(self):
        mapped = ContactVCardMapper.from_card(VCard.parse(MULTI_POINT_CARD))
        by_value = {point.value: point for point in mapped.points}
        # "cell" is consumed into the kind; "work" is the user's labelling.
        assert by_value["+1-555-0100"].label == "work"
        assert by_value["+1-555-0101"].label is None
        assert by_value["+1-555-0102"].label is None

    def test_pref_decides_the_primary_point_of_a_kind(self):
        card = VCard.parse(
            "BEGIN:VCARD\n"
            "VERSION:4.0\n"
            "FN:A\n"
            "TEL;TYPE=cell;PREF=2:+1\n"
            "TEL;TYPE=cell;PREF=1:+2\n"
            "END:VCARD\n"
        )
        points = ContactVCardMapper.from_card(card).points
        assert [point.is_primary for point in points] == [False, True]

    def test_first_point_of_a_kind_is_primary_without_pref(self):
        mapped = ContactVCardMapper.from_card(VCard.parse(MULTI_POINT_CARD))
        emails = [point for point in mapped.points if point.kind == "email"]
        assert [point.is_primary for point in emails] == [True, False]

    def test_categories_become_tags(self):
        mapped = ContactVCardMapper.from_card(VCard.parse(SIMPLE_CARD))
        assert mapped.tags == ["friend", "work"]

    def test_org_title_bday_note_are_mapped(self):
        card = VCard.parse(
            "BEGIN:VCARD\n"
            "VERSION:4.0\n"
            "FN:A\n"
            "ORG:Acme;R&D\n"
            "TITLE:Engineer\n"
            "BDAY:19900517\n"
            "NOTE:Met at a conference\\, Berlin\n"
            "END:VCARD\n"
        )
        mapped = ContactVCardMapper.from_card(card)
        assert mapped.company == "Acme"
        assert mapped.department == "R&D"
        assert mapped.title == "Engineer"
        assert mapped.birthday == date(1990, 5, 17)
        assert mapped.note == "Met at a conference, Berlin"

    def test_n_synthesises_the_name_when_fn_is_missing(self):
        card = VCard.parse("BEGIN:VCARD\nVERSION:4.0\nN:张;三;;;\nEND:VCARD\n")
        assert ContactVCardMapper.from_card(card).name == "张 三"

    def test_fn_wins_over_n(self):
        card = VCard.parse("BEGIN:VCARD\nVERSION:4.0\nFN:Alice\nN:Wang;Alice;;;\nEND:VCARD\n")
        assert ContactVCardMapper.from_card(card).name == "Alice"

    def test_a_card_without_a_name_is_rejected(self):
        card = VCard.parse("BEGIN:VCARD\nVERSION:4.0\nTEL:1\nEND:VCARD\n")
        with pytest.raises(VCardError):
            ContactVCardMapper.from_card(card)

    def test_uid_and_rev_are_reported(self):
        mapped = ContactVCardMapper.from_card(VCard.parse(SIMPLE_CARD))
        assert mapped.uid == "urn:uuid:4fbe8971-0bc3-424c-9c26-36c3e1eff6b1"
        assert mapped.rev == "20261220T120000Z"

    def test_unicode_name_survives_the_round_trip(self):
        contact = Contact(name="张三", company="北京公司")
        card = ContactVCardMapper.to_card(contact)
        mapped = ContactVCardMapper.from_card(VCard.parse(card.to_text()))
        assert mapped.name == "张三"
        assert mapped.company == "北京公司"

    def test_escaped_text_survives_the_round_trip(self):
        contact = Contact(name="A; B, C\\ D", note="line one\nline two")
        card = ContactVCardMapper.to_card(contact)
        raw = card.to_text()
        assert "\r\n " in raw or len(contact.note) < 20  # folded only when long
        mapped = ContactVCardMapper.from_card(VCard.parse(raw))
        assert mapped.name == contact.name
        assert mapped.note == contact.note

    def test_contact_round_trip(self):
        contact = Contact(
            name="张三",
            company="Acme",
            title="工程师",
            note="备注",
            tags=["朋友", "同事"],
            birthday=date(1990, 5, 17),
        )
        points = [
            ContactPoint(kind="mobile", value="13800000000", label="work", is_primary=True),
            ContactPoint(kind="email", value="zhangsan@example.com"),
        ]
        card = ContactVCardMapper.to_card(contact, points)
        mapped = ContactVCardMapper.from_card(VCard.parse(card.to_text()))

        assert mapped.name == contact.name
        assert mapped.company == contact.company
        assert mapped.title == contact.title
        assert mapped.note == contact.note
        assert mapped.tags == contact.tags
        assert mapped.birthday == contact.birthday
        assert [(point.kind, point.value, point.label) for point in mapped.points] == [
            (point.kind, point.value, point.label) for point in points
        ]

    def test_export_writes_a_uid_and_a_rev(self):
        card = ContactVCardMapper.to_card(Contact(name="A", id=7))
        assert card.get("UID").text().startswith("urn:uuid:")
        assert card.get("REV").text().endswith("Z")

    def test_uid_is_stable_for_the_same_contact(self):
        first = ContactVCardMapper.to_card(Contact(name="A", id=7)).get("UID").text()
        second = ContactVCardMapper.to_card(Contact(name="A", id=7)).get("UID").text()
        assert first == second

    def test_address_point_keeps_its_structured_value(self):
        original = VCardProperty.parse_line(
            "ADR;TYPE=home:;;123 Main St;Springfield;IL;62704;USA"
        )
        imported = ContactVCardMapper.points_from_card(VCard([original]))[0]
        exported = ContactVCardMapper.point_to_property(
            ContactPoint(kind=imported.kind, value=imported.value, label=imported.label)
        )
        assert exported.value == original.value
        assert exported.param("TYPE") == ["home"]

    def test_website_and_other_points_map_to_their_properties(self):
        website = ContactVCardMapper.point_to_property(
            ContactPoint(kind="website", value="https://example.com")
        )
        other = ContactVCardMapper.point_to_property(
            ContactPoint(kind="other", value="Pager 42")
        )
        assert website.name == "URL"
        assert other.name == "X-OTHER"

    def test_unknown_x_properties_are_ignored(self):
        card = VCard.parse("BEGIN:VCARD\nVERSION:4.0\nFN:A\nX-SOMETHING:1\nEND:VCARD\n")
        assert ContactVCardMapper.from_card(card).points == []

    def test_mapper_takes_no_identity_argument(self):
        """Identity is the token's, never the card's or the caller's."""
        import inspect

        for method in (
            ContactVCardMapper.from_card,
            ContactVCardMapper.to_card,
            ContactVCardMapper.points_from_card,
        ):
            assert "user_id" not in inspect.signature(method).parameters
