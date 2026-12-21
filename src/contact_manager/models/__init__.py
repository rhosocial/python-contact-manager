"""ActiveRecord models.

Imported from the package rather than from submodules -- the package is the
single import surface, and submodules import each other in a cycle-prone order
(``contact`` needs ``contact_point`` for its subquery, and ``contact_point``
needs ``base``).

The user and token tables are no longer this service's: the identity system
owns accounts and credentials.  The scope vocabulary lives in
:mod:`contact_manager.scopes` and is re-exported here for callers that already
import it from the model package.
"""

from ..scopes import DEFAULT_SCOPES, SCOPES
from .base import (
    JsonbListMixin,
    SearchableNameMixin,
    UserOwnedMixin,
    UserScopedQuery,
    normalize_name,
    pinyin_search_key,
    transaction,
)
from .contact import MAX_PAGE_SIZE, SORTABLE_FIELDS, Contact
from .contact_point import MAX_VALUE_LENGTH, POINT_KINDS, ContactPoint

#: Every model that needs a backend, in the order ``db.create_pool`` configures
#: them -- the first is the one ``configure()`` is called on and the rest share
#: the resulting instance.
MODELS = (Contact, ContactPoint)

__all__ = [
    "DEFAULT_SCOPES",
    "MAX_PAGE_SIZE",
    "MAX_VALUE_LENGTH",
    "MODELS",
    "POINT_KINDS",
    "SCOPES",
    "SORTABLE_FIELDS",
    "Contact",
    "ContactPoint",
    "JsonbListMixin",
    "SearchableNameMixin",
    "UserOwnedMixin",
    "UserScopedQuery",
    "normalize_name",
    "pinyin_search_key",
    "transaction",
]
