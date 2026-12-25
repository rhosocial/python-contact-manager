# src/contact_manager/scopes.py
"""The scope vocabulary this service publishes and enforces.

One definition, three readers: the ``AppManifest`` publishes these names, the
MCP assembly's per-tool policy enforces them, and the token issuer writes them
into ``local_tokens.scopes``.  A second list anywhere would drift, and the two
that drift first are "what we advertise" and "what we accept".

Every scope is namespaced ``<app_id>.<resource>:<action>``.  ``APP_ID`` is the
stable identity the management plane reads out of the manifest, so it is
defined once here, next to the scopes that spell it.

Two scopes, and deliberately no third for contact points: a token that may edit
a contact must be able to edit its phone numbers.  Splitting them would allow a
contact that is editable while its details are not, which is not a permission
anyone wants.
"""

from __future__ import annotations

APP_ID = "contact"
READ = f"{APP_ID}.contacts:read"
WRITE = f"{APP_ID}.contacts:write"
SCOPES: tuple[str, ...] = (READ, WRITE)
DEFAULT_SCOPES: tuple[str, ...] = SCOPES


class ScopeVocabulary:
    """Normalisation and validation of a requested scope list.

    A value object rather than a free function: the vocabulary it validates
    against is the vocabulary this module owns, so the check travels with the
    definition instead of being called through a name the caller has to
    remember to import.
    """

    SCOPES = SCOPES

    @classmethod
    def validate(cls, scopes) -> tuple[str, ...]:
        """Normalise and check *scopes* against the closed vocabulary."""
        wanted = tuple(dict.fromkeys(s.strip() for s in scopes if s and s.strip()))
        unknown = sorted(set(wanted) - set(cls.SCOPES))
        if unknown:
            raise ValueError(
                f"unknown scope(s): {', '.join(unknown)}; allowed: {', '.join(cls.SCOPES)}"
            )
        return wanted


__all__ = [
    "APP_ID",
    "DEFAULT_SCOPES",
    "READ",
    "SCOPES",
    "ScopeVocabulary",
    "WRITE",
]
