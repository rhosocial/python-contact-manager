"""Contact model — one person.

A person has several phone numbers, several email addresses and a postal
address, so those do not live in columns here: they are rows in
:class:`~contact_manager.models.contact_point.ContactPoint`.  This is the vCard
shape — RFC 6350 defines TEL, EMAIL, IMPP and ADR as *repeatable properties*, not
fixed fields.

What this model owns is the attributes that are inherently singular: who the
person is, where they work, when they were born, and how the caller has labelled
them.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Annotated, ClassVar

from pydantic import Field, field_validator
from rhosocial.activerecord.backend.expression.functions.array import array_agg
from rhosocial.activerecord.backend.expression.functions.json import json_build_object
from rhosocial.activerecord.backend.expression.sources.subquery import Subquery
from rhosocial.activerecord.backend.expression.types.string import TextType
from rhosocial.activerecord.backend.expression.value_types.parameter import Parameter
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.base.fields import DerivedField
from rhosocial.activerecord.field.soft_delete import DefaultAsyncSoftDeleteMixin
from rhosocial.activerecord.field.timestamp import DefaultTimestampMixin
from rhosocial.activerecord.model import AsyncActiveRecord

from ..tables import CONTACTS
from .base import JsonbListMixin, SearchableNameMixin, UserOwnedMixin, UserScopedQuery
from .contact_point import ContactPoint

#: Ceiling on any single page.  The MCP tool schema is derived from type hints,
#: so there is nothing upstream stopping a caller from asking for a million
#: rows; this clamp is the only backstop.
MAX_PAGE_SIZE = 100

#: How many candidate ids the contact-point pre-filter may contribute to a
#: search.  A wider net makes the second statement's ``IN`` list arbitrarily
#: long, which is a long placeholder list and a long parse on the database side.
#: Reaching it means the keyword is matching a great many phone numbers, at which
#: point the user would rather refine the search than page through all of it.
MAX_POINT_MATCHES = 2000

_JSON_LIST_FIELDS = ("tags",)

SORTABLE_FIELDS = (
    "name",
    "name_normalized",
    "company",
    "title",
    "birthday",
    "created_at",
    "updated_at",
)


def _point_list(dialect) -> Subquery:
    """Correlated subquery aggregating this contact's contact points.

    Each element is a self-contained object, so the order ``array_agg`` returns
    them in does not matter — unlike an aggregate spread across several parallel
    arrays, where an unspecified order would silently mis-pair columns.

    The ``kind``/``value``/... keys go in as inlined ``Parameter`` literals.
    Passed as bare strings the ORM renders them as *bound parameters*, and
    ``json_build_object`` is declared ``VARIADIC "any"``, so PostgreSQL fails the
    whole statement with ``could not determine data type of parameter $1``.
    Verified, not assumed — see the plan's section 5.5.
    """
    return Subquery(
        dialect,
        ContactPoint.query()
        .select(
            array_agg(
                dialect,
                json_build_object(
                    dialect,
                    Parameter(dialect, "id", inline=True),
                    ContactPoint.c.id,
                    Parameter(dialect, "kind", inline=True),
                    ContactPoint.c.kind,
                    Parameter(dialect, "value", inline=True),
                    ContactPoint.c.value,
                    Parameter(dialect, "label", inline=True),
                    ContactPoint.c.label,
                    Parameter(dialect, "is_primary", inline=True),
                    ContactPoint.c.is_primary,
                ),
            )
        )
        .where(ContactPoint.c.contact_id == Contact.c.id)
        .to_sql(),
    )


class Contact(
    UserOwnedMixin,
    SearchableNameMixin,
    JsonbListMixin,
    DefaultTimestampMixin,
    DefaultAsyncSoftDeleteMixin,
    AsyncActiveRecord,
):
    """A person, owned by exactly one user.

    ``__query_class__`` is what makes the isolation total: every read path —
    ``find_one``, ``find_all``, ``list_page``, ``search``, and each terminal
    method on the query object — is forced through the current identity.  A
    caller cannot reach another user's row by passing a different id.

    **There is no uniqueness constraint on the name.**  Two people called 张伟 is
    a real and common case, and a constraint would put that data outside the
    database rather than resolve it.  :meth:`find_same_name` reports candidates
    instead, and ``create_contact`` surfaces them as ``possible_duplicates``.
    """

    __primary_key__ = "id"
    __pk_auto_generated__ = True

    @classmethod
    def table_name(cls) -> str:
        return CONTACTS

    __query_class__ = UserScopedQuery
    __jsonb_list_fields__ = _JSON_LIST_FIELDS

    __search_source__ = "name"
    __search_normalized__ = "name_normalized"
    __search_pinyin__ = "name_pinyin"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: int | None = None
    #: Placeholder only — ``UserOwnedMixin.prepare_save_data`` overwrites it on
    #: every write, so the value a caller supplies is never what gets stored.
    user_id: str = ""
    name: str = ""
    #: Written by ``SearchableNameMixin.prepare_save_data`` on every write that
    #: carries a name.  Defaults only so the model constructs.
    name_normalized: str = ""
    name_pinyin: str = ""
    company: str | None = None
    title: str | None = None
    department: str | None = None
    birthday: date | None = None
    note: str | None = None
    avatar_url: str | None = None
    is_favorite: bool = False
    tags: list | None = Field(default_factory=list)

    point_list: ClassVar[Annotated[list | None, DerivedField(_point_list)]]

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("name must not be empty")
        return v.strip()

    @field_validator("tags")
    @classmethod
    def tags_are_scalars(cls, v: list | None) -> list | None:
        if v is None:
            return v
        cleaned = [str(t).strip() for t in v if str(t).strip()]
        return cleaned

    @property
    def age(self) -> int | None:
        """Age in whole years, or ``None`` without a birthday.

        Computed rather than stored: it changes every year without anything
        being written, so a stored value is wrong from the next new year on.
        """
        if self.birthday is None:
            return None
        today = datetime.now().date()
        return (
            today.year
            - self.birthday.year
            - ((today.month, today.day) < (self.birthday.month, self.birthday.day))
        )

    @property
    def is_birthday_today(self) -> bool:
        if self.birthday is None:
            return False
        today = datetime.now().date()
        return (today.month, today.day) == (self.birthday.month, self.birthday.day)

    @classmethod
    async def find_same_name(
        cls, name: str, limit: int = 5, exclude_id: int | None = None
    ) -> list[Contact]:
        """Return contacts whose normalised name matches ``name``.

        A hint for the caller, not a guard: duplicate names are legitimate, so
        this reports rather than blocks.  Reuses the already-derived
        ``name_normalized`` column, so it is a single indexed statement.

        ``exclude_id`` drops one contact from the result.  ``create_contact``
        needs it: the lookup runs after the insert, so without it every new
        contact would be reported as a possible duplicate of itself.
        """
        from .base import normalize_name

        normalized = normalize_name(name)
        if not normalized:
            return []
        q = cls.query().where(cls.c.name_normalized == normalized)
        if exclude_id is not None:
            q = q.where(cls.c.id != exclude_id)
        rows = await (
            q.order_by((cls.c.updated_at, "DESC"))
            .limit(max(1, min(limit, MAX_PAGE_SIZE)))
            .all()
        )
        return list(rows)

    @classmethod
    async def search(
        cls,
        keyword: str,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Contact], bool]:
        """Search the caller's contacts across every field a name might hide in.

        Returns ``(items, has_more)`` rather than a bare list.  A limit without
        a "there is more" signal is worse than no limit for an LLM client: the
        caller cannot tell 20 matches from 200, and silently reports an
        incomplete result as complete.

        Two statements, deliberately, and not a join.  The ORM exposes no
        ``distinct()`` on a query — ``is_distinct`` only reaches aggregate
        function expressions — so joining ``cm_contact_points`` would return one
        row per matching point and make both the page and the total wrong.  So
        the matching contact ids are resolved first, then the contacts are
        queried by id.  Both go through ``Model.query()``, so both carry the
        user filter and neither can reach another user's rows.
        """
        page = max(1, page)
        page_size = max(1, min(page_size, MAX_PAGE_SIZE))
        pattern = f"%{keyword.strip()}%"

        point_matches: list = []
        if pattern != "%%":
            points = await (
                ContactPoint.query()
                .where(ContactPoint.c.value.ilike(pattern))
                .order_by((ContactPoint.c.id, "ASC"))
                .limit(MAX_POINT_MATCHES)
                .all()
            )
            point_matches = sorted({p.contact_id for p in points})

        predicate = (
            (cls.c.name.ilike(pattern))
            | (cls.c.name_pinyin.ilike(pattern))
            | (cls.c.company.ilike(pattern))
            | (cls.c.note.ilike(pattern))
        )
        if point_matches:
            predicate = predicate | (cls.c.id.in_(point_matches))

        # An empty id list would render `IN ()`, which PostgreSQL rejects
        # outright, so the branch above only adds the predicate when there is
        # something to add.  `point_matches` is empty on the common path — a
        # keyword nobody has typed into a phone number — so this is not an edge
        # case.
        #
        # No COUNT here: `has_more` comes from the extra row fetched below, which
        # is what keeps this to a single statement.  Counting as well would make
        # it two, for a number the response does not report.
        offset = (page - 1) * page_size
        rows = list(
            await (
                cls.query()
                .where(predicate)
                .order_by((cls.c.name_normalized, "ASC"), (cls.c.id, "ASC"))
                .limit(page_size + 1)
                .offset(offset)
                .all()
            )
        )
        return rows[:page_size], len(rows) > page_size

    @classmethod
    async def list_page(
        cls,
        page: int = 1,
        page_size: int = 20,
        company: str | None = None,
        tag: str | None = None,
        favorite: bool | None = None,
        keyword: str | None = None,
        sort_by: str = "name_normalized",
        sort_order: str = "asc",
    ) -> tuple[list[Contact], int, int, int]:
        q = cls.query()

        if company is not None:
            q = q.where(cls.c.company == company)
        if favorite is not None:
            q = (
                q.where(cls.c.is_favorite.is_true())
                if favorite
                else q.where(cls.c.is_favorite.is_false())
            )
        if keyword:
            pattern = f"%{keyword}%"
            q = q.where(
                (cls.c.name.ilike(pattern))
                | (cls.c.name_pinyin.ilike(pattern))
                | (cls.c.company.ilike(pattern))
            )
        if tag:
            # JSONB has no containment operator on the ORM's field proxy — the
            # expression layer exposes only comparison, IN, BETWEEN, LIKE/ILIKE
            # and the boolean helpers, and `jsonb @> jsonb` is not among them.
            #
            # The column is also cast, which is not optional: PostgreSQL has no
            # `jsonb ~~* unknown` operator, so `"tags" ILIKE $1` is an error and
            # not merely an imprecise match.
            #
            # Matching the element *with its JSON quotes* is what makes this
            # exact rather than a substring search: the text form of a JSONB
            # array is `["friend", "work"]`, so `%"friend"%` cannot also match an
            # element called `friendship`.  `json.dumps` produces the same
            # escaping the stored text form uses, so a tag containing a quote or
            # a backslash still matches exactly.
            needle = json.dumps(tag, ensure_ascii=False)
            q = q.where(
                cls.c.tags.cast(TextType(cls.backend().dialect)).ilike(f"%{needle}%")
            )

        total = await q.count()

        column = getattr(cls.c, sort_by, None)
        if column is None or sort_by not in SORTABLE_FIELDS:
            column = cls.c.name_normalized
        direction = "DESC" if sort_order == "desc" else "ASC"
        # The id tiebreaker matters: without it two contacts sharing a name can
        # come back in either order between pages, so an item can appear on two
        # pages or on none.
        q = q.order_by((column, direction), (cls.c.id, "ASC"))

        offset = (page - 1) * page_size
        items = list(await q.limit(page_size).offset(offset).all())

        return items, total, page, page_size
