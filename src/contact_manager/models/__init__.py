"""ActiveRecord models: the address book, plus the identity models it relies on.

Two groups, deliberately kept apart:

* the **address book** — ``Contact`` / ``ContactPoint`` and the mixins that make
  every read and write user-scoped.  This service owns these tables and their
  models.
* the **identity models** — ``AsyncUser`` / ``AsyncUserInfo`` /
  ``AsyncPasswordAuth`` / ``AsyncLocalToken``.  These come from
  ``rhosocial.user`` and are imported here so one list can bind all of them to
  the request's connection.  This project must not declare them a second time:
  the library owns their names, their schema and their DDL.

Imported from the package rather than from submodules — the package is the
single import surface, and submodules import each other in a cycle-prone order.

The PostgreSQL side is not here: these models are dialect-neutral, and the DDL
statements plus the plan that orders them live one level down, in
:mod:`contact_manager.models.impl.postgres`.
"""

from rhosocial.user.models.identity.models import AsyncUser
from rhosocial.user.models.identity.password import AsyncPasswordAuth
from rhosocial.user.models.identity.profile import AsyncUserInfo
from rhosocial.user.models.identity.token import AsyncLocalToken

from ..scopes import (
    APP_ID,
    DEFAULT_SCOPES,
    READ,
    SCOPES,
    WRITE,
    ScopeVocabulary,
)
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

#: The library models this process binds to its pooled connection.  They are
#: async twins because every path here is async: the login surface, the session
#: verifier and the token verifier all query through them.
IDENTITY_MODELS = (AsyncUser, AsyncUserInfo, AsyncPasswordAuth, AsyncLocalToken)

#: The models this service declares itself.
APP_MODELS = (Contact, ContactPoint)

#: Every model that needs a backend, in the order ``db.request_scope`` binds
#: them.  Also read by ``config.configure_logging``, which has to reach each
#: model's private ``LoggingConfig`` (the ORM gives every model class its own,
#: so a single global setting does not cover them).
MODELS = IDENTITY_MODELS + APP_MODELS

__all__ = [
    "APP_ID",
    "APP_MODELS",
    "DEFAULT_SCOPES",
    "IDENTITY_MODELS",
    "MAX_PAGE_SIZE",
    "MAX_VALUE_LENGTH",
    "MODELS",
    "POINT_KINDS",
    "READ",
    "SCOPES",
    "SORTABLE_FIELDS",
    "ScopeVocabulary",
    "WRITE",
    "AsyncLocalToken",
    "AsyncPasswordAuth",
    "AsyncUser",
    "AsyncUserInfo",
    "Contact",
    "ContactPoint",
    "JsonbListMixin",
    "SearchableNameMixin",
    "UserOwnedMixin",
    "UserScopedQuery",
    "normalize_name",
    "pinyin_search_key",
]
