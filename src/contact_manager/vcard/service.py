# src/contact_manager/vcard/service.py
"""vCard import and export as address-book operations.

This is the business core shared by the MCP tools and the CLI commands: both
adapters do nothing but parse their own input and project the typed results
below onto their protocol.  Every database access goes through the ordinary
user-scoped models, so identity comes from the token and the ``cm_`` namespace
is the only one touched -- there is no vCard-specific query path that could
bypass either.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, ValidationError

from ..db import transaction
from ..models import Contact, ContactPoint
from .card import VCard
from .errors import VCardError
from .mapping import ContactVCardMapper


class DuplicateHint(BaseModel):
    """A same-name contact the caller may want to merge into."""

    id: int
    name: str
    company: Optional[str] = None


class VCardImportResult(BaseModel):
    """What one imported card became."""

    contact_id: int
    name: str
    point_ids: list[int] = Field(default_factory=list)
    uid: Optional[str] = None
    rev: Optional[str] = None
    possible_duplicates: list[DuplicateHint] = Field(default_factory=list)


class VCardExportResult(BaseModel):
    """The card text plus the identity it was written with."""

    contact_id: int
    uid: str
    vcard: str


class VCardService:
    """Import and export vCards on behalf of the authenticated caller."""

    @classmethod
    async def import_cards(cls, text: str) -> list[VCardImportResult]:
        """Import every card in *text*, all or nothing.

        The whole batch is one transaction: a card three of five that fails
        validation must not leave the address book holding the first two.  All
        cards are mapped before anything is written, so a malformed card is
        reported before the first row exists.
        """
        cards = VCard.parse_many(text)
        mapped = [ContactVCardMapper.from_card(card) for card in cards]

        results: list[VCardImportResult] = []
        async with transaction():
            for position, item in enumerate(mapped, start=1):
                try:
                    contact = Contact(
                        name=item.name,
                        company=item.company,
                        title=item.title,
                        department=item.department,
                        birthday=item.birthday,
                        note=item.note,
                        tags=item.tags,
                    )
                    await contact.save()

                    point_ids: list[int] = []
                    for spec in item.points:
                        # contact_id comes from the contact just saved, never
                        # from the card -- the vCard is not allowed to attach a
                        # point to somebody else's contact.
                        point = ContactPoint(
                            contact_id=contact.id,
                            kind=spec.kind,
                            value=spec.value,
                            label=spec.label,
                        )
                        await point.save()
                        if spec.is_primary:
                            await point.make_primary()
                        point_ids.append(point.id)
                except ValidationError as exc:
                    # The card parsed but a value does not fit the model (an
                    # address over 500 characters, a name over 100).  Report it
                    # as a card problem rather than as a Pydantic traceback.
                    raise VCardError(f"card {position} cannot be imported: {exc}") from exc

                duplicates = await Contact.find_same_name(
                    item.name, exclude_id=contact.id
                )
                results.append(
                    VCardImportResult(
                        contact_id=contact.id,
                        name=contact.name,
                        point_ids=point_ids,
                        uid=item.uid,
                        rev=item.rev,
                        possible_duplicates=[
                            DuplicateHint(
                                id=duplicate.id,
                                name=duplicate.name,
                                company=duplicate.company,
                            )
                            for duplicate in duplicates
                        ],
                    )
                )
        return results

    @classmethod
    async def export_card(cls, contact_id: int) -> VCardExportResult:
        """Render one of the caller's contacts as a vCard 4.0 text."""
        # The contact is resolved first: the soft-delete filter lives on it, so
        # reading its points directly would keep a deleted contact's details
        # enumerable (hard rule 10).
        contact = await Contact.find_one(contact_id)
        if contact is None:
            raise VCardError(f"Contact {contact_id} not found", code=VCardError.NOT_FOUND)

        points = await ContactPoint.for_contact(contact.id)
        card = ContactVCardMapper.to_card(contact, points)
        return VCardExportResult(
            contact_id=contact.id,
            uid=ContactVCardMapper.uid_for(contact),
            vcard=card.to_text(),
        )
