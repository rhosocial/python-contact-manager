# src/contact_manager/vcard/card.py
"""A vCard object: an ordered property list that parses from and writes to text.

The object keeps BEGIN/END out of its property list but keeps VERSION in it, so
a parsed card and a hand-built one have the same shape.  :meth:`VCard.to_text`
always emits exactly one VERSION line, whatever the list contains -- that is
the one property whose absence makes a card invalid, so it is not something a
caller can forget.
"""

from __future__ import annotations

from typing import Iterable, Iterator, Optional

from .errors import VCardError
from .property import VCardProperty
from .text import VCardText


class VCard:
    """One ``BEGIN:VCARD`` ... ``END:VCARD`` object."""

    VERSION = "4.0"

    #: Only 4.0 is accepted.  A 3.0 card has a different escaping rule for the
    #: colon and a different property vocabulary; silently importing it as 4.0
    #: is how a phone number ends up with a stray backslash.
    SUPPORTED_VERSIONS = ("4.0",)

    def __init__(self, properties: Optional[Iterable[VCardProperty]] = None) -> None:
        self.properties: list[VCardProperty] = list(properties or ())

    def __iter__(self) -> Iterator[VCardProperty]:
        return iter(self.properties)

    def __len__(self) -> int:
        return len(self.properties)

    def __repr__(self) -> str:
        return f"VCard({len(self.properties)} properties)"

    @classmethod
    def parse(cls, text: str) -> VCard:
        """Parse exactly one card, raising if the text holds none or several."""
        cards = cls.parse_many(text)
        if len(cards) != 1:
            raise VCardError(f"expected exactly one vCard, found {len(cards)}")
        return cards[0]

    @classmethod
    def parse_many(cls, text: str) -> list[VCard]:
        """Parse every card in *text*, in order.

        Logical lines are counted from the start of the input so an error can
        name a position; the count is of unfolded lines, which is what a reader
        of the file can find with an editor.
        """
        cards: list[VCard] = []
        current: Optional[VCard] = None
        for number, line in enumerate(VCardText.unfold(text), start=1):
            if not line.strip():
                continue
            prop = VCardProperty.parse_line(line)
            if prop.name == "BEGIN":
                if current is not None:
                    raise VCardError(f"nested BEGIN:VCARD at logical line {number}")
                if prop.text().strip().casefold() != "vcard":
                    raise VCardError(
                        f"unsupported BEGIN:{prop.text()} at logical line {number}"
                    )
                current = cls()
            elif prop.name == "END":
                if current is None:
                    raise VCardError(f"END:VCARD without BEGIN at logical line {number}")
                if prop.text().strip().casefold() != "vcard":
                    raise VCardError(
                        f"unsupported END:{prop.text()} at logical line {number}"
                    )
                current.validate()
                cards.append(current)
                current = None
            elif current is None:
                raise VCardError(
                    f"property {prop.name} outside BEGIN:VCARD at logical line {number}"
                )
            else:
                current.properties.append(prop)
        if current is not None:
            raise VCardError("missing END:VCARD")
        if not cards:
            raise VCardError("no vCard found")
        return cards

    def validate(self) -> None:
        """Enforce the one structural rule every consumer depends on."""
        versions = [prop.text().strip() for prop in self.all("VERSION")]
        if len(versions) != 1:
            raise VCardError("a vCard must carry exactly one VERSION property")
        if versions[0] not in self.SUPPORTED_VERSIONS:
            supported = ", ".join(self.SUPPORTED_VERSIONS)
            raise VCardError(
                f"unsupported vCard version {versions[0]!r}; supported: {supported}"
            )

    def all(self, name: str) -> list[VCardProperty]:
        """Every property with this name, in card order."""
        wanted = name.upper()
        return [prop for prop in self.properties if prop.name == wanted]

    def get(self, name: str) -> Optional[VCardProperty]:
        """The first property with this name, or ``None``."""
        found = self.all(name)
        return found[0] if found else None

    def add(self, prop: VCardProperty) -> VCard:
        self.properties.append(prop)
        return self

    def remove(self, name: str) -> None:
        wanted = name.upper()
        self.properties = [prop for prop in self.properties if prop.name != wanted]

    def to_text(self) -> str:
        """Serialise with CRLF line breaks and 75-octet folding.

        CRLF is the wire format RFC 6350 §3.2 requires; it is not the LF that
        source files in this repository use, and the two must not be confused.
        """
        lines = ["BEGIN:VCARD", f"VERSION:{self.VERSION}"]
        lines.extend(
            prop.to_line()
            for prop in self.properties
            if prop.name not in ("BEGIN", "END", "VERSION")
        )
        lines.append("END:VCARD")
        return "".join(
            VCardText.fold(line) + VCardText.LINE_BREAK for line in lines
        )
