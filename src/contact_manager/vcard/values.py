# src/contact_manager/vcard/values.py
"""Typed vCard values: structured N and ADR, plus the date/timestamp forms.

N and ADR are *structured* TEXT values -- semicolon-separated components, each
escaped independently.  Modelling them as objects (rather than as the joined
string) is what keeps the component order explicit: N is family, given,
additional, prefix, suffix and ADR is post office box, extended, street,
locality, region, postal code, country, and a tuple index is exactly the kind
of thing that gets swapped without anyone noticing.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import ClassVar, Optional

from pydantic import BaseModel

from .property import VCardProperty
from .text import VCardText


class StructuredName(BaseModel):
    """The five components of an N property, in RFC 6350 §6.2.2 order."""

    family: str = ""
    given: str = ""
    additional: str = ""
    prefix: str = ""
    suffix: str = ""

    COMPONENT_COUNT: ClassVar[int] = 5

    @classmethod
    def from_property(cls, prop: VCardProperty) -> StructuredName:
        parts = prop.components()
        parts += [""] * (cls.COMPONENT_COUNT - len(parts))
        family, given, additional, prefix, suffix = parts[: cls.COMPONENT_COUNT]
        return cls(
            family=family,
            given=given,
            additional=additional,
            prefix=prefix,
            suffix=suffix,
        )

    def components(self) -> list[str]:
        return [self.family, self.given, self.additional, self.prefix, self.suffix]

    def to_property(self) -> VCardProperty:
        parts = self.components()
        while parts and not parts[-1]:
            parts.pop()
        value = ";".join(VCardText.escape(part) for part in parts)
        return VCardProperty("N", value)

    def display_name(self) -> str:
        """A readable fallback for FN.

        Family-name-first when the family name is CJK, because 张三 is
        family=张 given=三 and the Western order would render 三张.  The
        heuristic is confined to this fallback: FN, when present, always wins.
        """
        cjk = any("\u3400" <= char <= "\u9fff" for char in self.family)
        if cjk:
            ordered = [self.prefix, self.family, self.given, self.additional, self.suffix]
        else:
            ordered = [self.prefix, self.given, self.additional, self.family, self.suffix]
        return " ".join(part for part in ordered if part)


class StructuredAddress(BaseModel):
    """The seven components of an ADR property, in RFC 6350 §6.3.1 order."""

    post_office_box: str = ""
    extended: str = ""
    street: str = ""
    locality: str = ""
    region: str = ""
    postal_code: str = ""
    country: str = ""

    COMPONENT_COUNT: ClassVar[int] = 7

    @classmethod
    def from_property(cls, prop: VCardProperty) -> StructuredAddress:
        parts = prop.components()
        parts += [""] * (cls.COMPONENT_COUNT - len(parts))
        return cls(
            post_office_box=parts[0],
            extended=parts[1],
            street=parts[2],
            locality=parts[3],
            region=parts[4],
            postal_code=parts[5],
            country=parts[6],
        )

    def components(self) -> list[str]:
        return [
            self.post_office_box,
            self.extended,
            self.street,
            self.locality,
            self.region,
            self.postal_code,
            self.country,
        ]

    def to_property(self) -> VCardProperty:
        parts = self.components()
        while parts and not parts[-1]:
            parts.pop()
        value = ";".join(VCardText.escape(part) for part in parts)
        return VCardProperty("ADR", value)

    def to_stored(self) -> str:
        """The ADR value as kept in a contact point.

        A contact point has one value column, and the ADR value *is* the
        structured address -- so the structure is kept rather than flattened
        into a display string, and an export can rebuild the exact property.
        """
        return self.to_property().value

    @classmethod
    def from_stored(cls, value: str) -> StructuredAddress:
        """Read a contact point value back.

        A value without an unescaped semicolon came from a caller who typed an
        address by hand (``--address "123 Main St"``), so it is the street
        component rather than a one-component ADR with the street in the
        post-office-box slot.
        """
        if len(VCardText.split(value, ";")) == 1:
            return cls(street=VCardText.unescape(value))
        return cls.from_property(VCardProperty("ADR", value))

    def display(self) -> str:
        """One-line rendering for human output."""
        ordered = [
            self.post_office_box,
            self.extended,
            self.street,
            self.locality,
            self.region,
            self.postal_code,
            self.country,
        ]
        return ", ".join(part for part in ordered if part)


class VCardDate:
    """Reading and writing the date and timestamp forms used by BDAY and REV."""

    #: A date, with or without dashes, anywhere in the value.  BDAY may carry
    #: a time, a timezone, or a ``--MMDD`` form without a year.
    DATE = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})")

    #: Basic and extended forms, with the trailing Z already removed.
    TIMESTAMP_FORMATS: ClassVar[tuple[str, ...]] = (
        "%Y%m%dT%H%M%S",
        "%Y%m%dT%H%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    )

    @classmethod
    def parse_date(cls, value: str) -> Optional[date]:
        """The date in a vCard date-and-or-time value, or ``None``.

        ``--0517`` (a birthday with no year) has no representation in a
        ``DATE`` column, so it is reported as absent rather than guessed.
        """
        match = cls.DATE.search(value)
        if match is None:
            return None
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None

    @classmethod
    def format_date(cls, value: date) -> str:
        """RFC 6350's basic date form, e.g. ``19900517``."""
        return value.strftime("%Y%m%d")

    @classmethod
    def parse_timestamp(cls, value: str) -> Optional[datetime]:
        """The timestamp in a REV value, or ``None``.

        A vCard timestamp without a zone is UTC by definition (§6.7.4), so no
        local-time assumption is made.
        """
        text = value.strip()
        has_zone = text.endswith("Z")
        if has_zone:
            text = text[:-1]
        for fmt in cls.TIMESTAMP_FORMATS:
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    @classmethod
    def format_timestamp(cls, value: datetime) -> str:
        """UTC basic timestamp, e.g. ``19961022T140000Z``."""
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
