"""Mixins and query classes shared across models.

Nothing here declares business logic or table columns; these are the pieces
that more than one model needs, and — for the user-scoping pair — the single
copy of security-critical code.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import ClassVar

from pypinyin import Style, lazy_pinyin
from rhosocial.activerecord.interface.update import IDataPreparationBehavior
from rhosocial.activerecord.query import AsyncActiveQuery

from ..identity import current_subject


class UserScopedQuery(AsyncActiveQuery):
    """Attaches the current identity to ``where_clause`` at construction time.

    The seam is ``__init__`` rather than the terminal methods on purpose.
    ``AsyncQueryMixin.query()`` is ``return cls.__query_class__(cls)``
    (``base/query_mixin.py:135``) and ``AsyncActiveQuery.__init__`` is
    synchronous (``query/active_query.py:421``), so a predicate attached here is
    present in ``where_clause`` before any execution path reads it.

    That makes one override cover ``all`` / ``one`` / ``count`` / ``exists`` /
    ``aggregate`` / ``sum_`` / ``avg`` / ``min_`` / ``max_`` / ``update_all`` /
    ``delete_all``, plus whatever terminal methods are added later.  Overriding
    the terminal methods instead would require five or six separate patches,
    because the execution paths are not unified: ``count`` and the numeric
    aggregates funnel into ``await self.aggregate()`` (``aggregate.py:450``)
    while ``all()`` goes through ``self.to_sql()`` and ``fetch_all``.  Missing
    one of those patches raises nothing and silently returns another user's
    rows.
    """

    def __init__(self, model_class, *, user_scope: bool = True):
        super().__init__(model_class)
        if user_scope:
            self.where(model_class.c.user_id == current_subject())


class UserOwnedMixin(IDataPreparationBehavior):
    """Forces ``user_id`` on every write so ownership never comes from a caller.

    The column default exists only so that ``Contact(name=...)`` constructs;
    it is overwritten here before the statement is built, so the placeholder
    never reaches the database.  Applying it on UPDATE as well as INSERT means
    no code path can transfer a schedule to another user.
    """

    @classmethod
    def unscoped(cls):
        """Return a query that ignores the current identity.

        Management-plane only — migrations and audits.  Never reachable from an
        MCP tool or a business command.  Note that it also bypasses the
        soft-delete filter, because it constructs the query class directly
        instead of going through ``Model.query()``; that is the intent, since
        management wants to see deleted rows too.
        """
        return cls.__query_class__(cls, user_scope=False)

    def prepare_save_data(self, data: dict, is_new: bool) -> dict:
        subject = current_subject()
        data["user_id"] = subject
        # Also reflect it on the instance: the framework hands this method a
        # payload, not the model, so without this the in-memory object would keep
        # the placeholder while the stored row has the real owner.
        self.user_id = subject
        return data


class JsonbListMixin(IDataPreparationBehavior):
    """Serialises ``list`` fields into the JSON string PostgreSQL JSONB expects.

    This is a ``prepare_save_data`` hook rather than an ``_insert_internal``
    override on purpose: ``bulk_create`` also goes through
    ``_prepare_save_data`` (``base/bulk_operations.py:397``) but never through
    ``_insert_internal``, so overriding only the latter leaves bulk-loaded rows
    with the default adapter turning ``[]`` into the JSON *object* ``{}``, which
    then fails to read back.
    """

    __jsonb_list_fields__: ClassVar[tuple[str, ...]] = ()

    def prepare_save_data(self, data: dict, is_new: bool) -> dict:
        for key in self.__jsonb_list_fields__:
            value = data.get(key)
            if isinstance(value, list):
                data[key] = json.dumps(value, ensure_ascii=False)
        return data


def normalize_name(raw: str) -> str:
    """Fold a name to the form used for comparison and de-duplication hints.

    NFKC first, because it is what collapses full-width characters to their ASCII
    equivalents — ``张　三`` (with an ideographic space) and ``张三`` are the same
    name and would otherwise look like two.

    Then *all* whitespace is removed, not collapsed.  Collapsing would still leave
    ``张 三`` and ``张三`` comparing unequal, and in a Chinese name a space is a
    separator rather than part of the name; in a Latin one, ``Alice Wang`` and
    ``AliceWang`` are likewise the same person.  The same reasoning removes the
    space in ``Alice Wang``, which is what the pinyin key wants too.

    Finally case-folded, so ``Alice`` and ``alice`` match.

    This is a *comparison key*, never displayed.  ``name`` keeps the spelling and
    spacing the caller gave.
    """
    folded = unicodedata.normalize("NFKC", raw or "")
    return "".join(folded.split()).casefold()


def pinyin_search_key(raw: str) -> str:
    """Build the string stored in ``name_pinyin`` and searched with ILIKE.

    The full transliteration, then the initials when they differ from it —
    ``zhangsan zs`` for 张三, ``AliceWang`` for Alice Wang.  Searching either
    form then hits the row, which is what someone typing a name in either style
    expects.

    The initials half is omitted when it would duplicate the full form, which is
    what happens for names that contain no Chinese: ``lazy_pinyin`` passes
    non-Chinese text through untouched, so ``FIRST_LETTER`` of ``AliceWang`` is
    ``AliceWang``.  Latin initials are therefore not searchable — ``AW`` will not
    find Alice Wang.  A substring search on ``Alice``, ``Wang`` or ``name``
    still does.

    The result is lower-cased.  ``lazy_pinyin`` preserves the case of
    non-Chinese text, so without this ``Alice Wang`` and ``alicewang`` would
    derive two different keys for the same person.  Search is ``ILIKE`` and so
    case-insensitive either way; lower-casing just makes the stored value
    uniform, which keeps the "same name, same key" invariant checkable.

    Whitespace is stripped *before* transliterating for the same reason
    ``normalize_name`` strips it: otherwise ``lazy_pinyin`` would carry the
    spaces through and ``alicewang`` would not match.
    """
    text = "".join((raw or "").split())
    if not text:
        return ""
    full = "".join(lazy_pinyin(text))
    initials = "".join(lazy_pinyin(text, style=Style.FIRST_LETTER))
    key = full if initials == full else f"{full} {initials}"
    return key.strip().lower()


class SearchableNameMixin(IDataPreparationBehavior):
    """Derives the normalised and pinyin forms of a name on every write.

    A ``prepare_save_data`` hook rather than a model validator, because the
    derived columns have to be written in the *same statement* as the name they
    come from.  A validator would run on assignment, and an UPDATE that changes
    only one of the two would leave them inconsistent.

    On UPDATE the payload carries only dirty fields
    (``base/base.py:1072``), so a write that does not touch the name does not
    recompute these either — which is correct, and needs no ``is_new`` check.

    Flat mixin: mix it into the model alongside the others rather than
    subclassing it.  ``_prepare_save_data`` walks the whole MRO and calls the
    hook on every ``IDataPreparationBehavior`` subclass it finds, so a subclass
    of a mixin would run that hook twice.
    """

    #: The model field the derived columns are computed from, and the two
    #: columns written in its place.  Subclasses set these as class attributes.
    __search_source__: ClassVar[str] = "name"
    __search_normalized__: ClassVar[str] = "name_normalized"
    __search_pinyin__: ClassVar[str] = "name_pinyin"

    def prepare_save_data(self, data: dict, is_new: bool) -> dict:
        source = data.get(self.__search_source__)
        if isinstance(source, str):
            data[self.__search_normalized__] = normalize_name(source)
            data[self.__search_pinyin__] = pinyin_search_key(source)
        return data


@asynccontextmanager
async def transaction() -> AsyncIterator[None]:
    """Run a unit of work in a transaction, joining one that is already open.

    Prefers the pool's ``transaction()``, which already handles reentrancy and
    rollback and is scoped to the current task's connection.  The fallback is
    ``Model.transaction()``, whose manager is instance-level: a nested call on a
    shared backend would commit the enclosing unit's work early and then let the
    outer context commit again.
    """
    # Imported here, not at module scope: db.py imports the models, so a
    # top-level import would be circular.
    from ..db import current_pool
    from .contact import Contact

    pool = current_pool()
    if pool is not None:
        async with pool.transaction():
            yield
        return
    backend = Contact.backend()
    if backend.in_transaction:
        yield
    else:
        async with Contact.transaction():
            yield
