"""ActiveRecord models.

Imported from the package rather than from submodules — the package is the
single import surface, and submodules import each other in a cycle-prone order
(``contact`` needs ``contact_point`` for its subquery, and ``contact_point``
needs ``base``).
"""

from .base import (
    JsonbListMixin,
    SearchableNameMixin,
    UserOwnedMixin,
    UserScopedQuery,
    normalize_name,
    pinyin_search_key,
)
from .contact import MAX_PAGE_SIZE, SORTABLE_FIELDS, Contact
from .contact_point import MAX_VALUE_LENGTH, POINT_KINDS, ContactPoint
from .token import ApiToken, ApiTokenScope, generate_token, hash_token
from .user import (
    APP_ID,
    DEFAULT_SCOPES,
    READ,
    SCOPES,
    WRITE,
    User,
    UserAccountMixin,
    transaction,
    validate_scopes,
)

#: Every model that needs a backend, in the order ``db.create_pool`` configures
#: them — the first is the one ``configure()`` is called on and the rest share
#: the resulting instance.  Also read by ``config.configure_logging``, which has
#: to reach each model's private ``LoggingConfig`` (the ORM gives every model
#: class its own, so a single global setting does not cover them).
MODELS = (Contact, ContactPoint, User, ApiToken, ApiTokenScope)

__all__ = [
    "APP_ID",
    "DEFAULT_SCOPES",
    "MAX_PAGE_SIZE",
    "MAX_VALUE_LENGTH",
    "MODELS",
    "POINT_KINDS",
    "READ",
    "SCOPES",
    "SORTABLE_FIELDS",
    "WRITE",
    "ApiToken",
    "ApiTokenScope",
    "Contact",
    "ContactPoint",
    "JsonbListMixin",
    "SearchableNameMixin",
    "User",
    "UserAccountMixin",
    "UserOwnedMixin",
    "UserScopedQuery",
    "generate_token",
    "hash_token",
    "normalize_name",
    "pinyin_search_key",
    "transaction",
    "validate_scopes",
]
