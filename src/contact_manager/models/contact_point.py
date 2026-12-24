"""ContactPoint model — one way to reach a contact.

A person has several phone numbers, several email addresses and a postal address,
so each of those is its own row.  This is the vCard shape: RFC 6350 defines TEL,
EMAIL, IMPP and ADR as repeatable properties, and ``kind`` here is the
vCard property name.

Hard-deleted, with no ``deleted_at``.  A point is a child collection with no
independent meaning — once the contact is gone the phone numbers are garbage,
not history.  That is the same argument that puts ``api_token_scopes`` on
``ON DELETE CASCADE``.  The cost is that removing a phone number cannot be
undone; if that is ever needed, add the soft-delete column and change the
foreign key to RESTRICT.
"""

from __future__ import annotations

from typing import ClassVar, List, Optional

from pydantic import field_validator
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.field.timestamp import DefaultTimestampMixin
from rhosocial.activerecord.model import AsyncActiveRecord

from ..tables import CONTACT_POINTS
from .base import UserOwnedMixin, UserScopedQuery

#: Closed vocabulary.  Kept in step with the vCard property names it stands for,
#: plus ``other`` for anything that does not fit — an open vocabulary would make
#: "give me this person's phone numbers" an unbounded question.
POINT_KINDS: tuple[str, ...] = (
    "mobile",
    "phone",
    "fax",
    "email",
    "im",
    "website",
    "address",
    "other",
)

#: Ceiling on a stored value.  ``VARCHAR(500)`` in the DDL; validating here means
#: the error arrives before the statement is built rather than as a truncation
#: or a driver error.
MAX_VALUE_LENGTH = 500


class ContactPoint(
    UserOwnedMixin,
    DefaultTimestampMixin,
    AsyncActiveRecord,
):
    """One (kind, value) pair belonging to exactly one contact.

    ``user_id`` is carried here even though it is derivable from the contact, so
    that ``ContactPoint`` is independently ``UserScopedQuery``-able.  That is a
    second barrier, not the first: reading points is only correct *through* a
    contact, because the soft-delete filter lives on the contact.  See rule 10
    in ``AGENTS.md``.
    """

    __primary_key__ = "id"
    __query_class__ = UserScopedQuery

    @classmethod
    def table_name(cls) -> str:
        """The table this model's rows live in."""
        return CONTACT_POINTS

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Optional[int] = None
    #: Placeholder only — ``UserOwnedMixin.prepare_save_data`` overwrites it.
    #: Text for the same reason as ``Contact.user_id``: the row owner is one
    #: opaque key whichever identity system the deployment selected.
    user_id: str = ""
    #: Supplied by the caller but only ever assigned from a resolved
    #: ``Contact.id`` — see rule 9 in ``AGENTS.md``.  ``UserOwnedMixin`` forces
    #: ``user_id`` and says nothing about this column, so a caller value written
    #: straight through would attach a row to somebody else's contact.
    contact_id: int = 0
    kind: str = "other"
    value: str = ""
    label: Optional[str] = None
    is_primary: bool = False

    @field_validator("kind")
    @classmethod
    def known_kind(cls, v: str) -> str:
        candidate = (v or "").strip().lower()
        if candidate not in POINT_KINDS:
            raise ValueError(
                f"kind must be one of {', '.join(POINT_KINDS)}; got {v!r}"
            )
        return candidate

    @field_validator("value")
    @classmethod
    def value_present(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("value must not be empty")
        cleaned = v.strip()
        if len(cleaned) > MAX_VALUE_LENGTH:
            raise ValueError(
                f"value must be at most {MAX_VALUE_LENGTH} characters"
            )
        return cleaned

    @field_validator("label")
    @classmethod
    def label_blank_to_none(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        cleaned = v.strip()
        return cleaned or None

    @classmethod
    async def for_contact(
        cls,
        contact_id: int,
        kind: Optional[str] = None,
    ) -> List["ContactPoint"]:
        """Return the caller's points for one contact, ordered for display.

        Primary first, then by kind, then by id, so the order is stable between
        calls — an unstable order makes a client that pages through points skip
        or repeat entries.
        """
        q = cls.query().where(cls.c.contact_id == contact_id)
        if kind is not None:
            q = q.where(cls.c.kind == kind)
        rows = await q.order_by((cls.c.is_primary, "DESC"), (cls.c.id, "ASC")).all()
        return list(rows)

    async def make_primary(self) -> None:
        """Mark this point primary and demote the rest of the same kind.

        Scoped to ``(contact_id, kind)``: the primary work number and the
        primary mobile number are independent choices, and demoting across kinds
        would silently discard one of them.
        """
        now = self.__class__.c
        await (
            self.__class__.query()
            .where(
                (now.contact_id == self.contact_id)
                & (now.kind == self.kind)
                & (now.id != self.id)
                & (now.is_primary.is_true())
            )
            .update_all({"is_primary": False})
        )
        self.is_primary = True
        await self.save()
