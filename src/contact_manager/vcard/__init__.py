# src/contact_manager/vcard/__init__.py
"""RFC 6350 vCard 4.0 interoperability.

The package is layered the way the application is: the codec
(:class:`VCardText`, :class:`VCardProperty`, :class:`VCard`) knows the format
and nothing about this address book; :class:`ContactVCardMapper` knows the two
shapes and nothing about the database; :class:`VCardService` is the business
core the MCP and CLI adapters call.
"""

from .card import VCard
from .errors import VCardError
from .mapping import ContactVCardMapper, VCardContact, VCardPoint
from .property import VCardProperty
from .service import DuplicateHint, VCardExportResult, VCardImportResult, VCardService
from .text import VCardText
from .values import StructuredAddress, StructuredName, VCardDate

__all__ = [
    "ContactVCardMapper",
    "DuplicateHint",
    "StructuredAddress",
    "StructuredName",
    "VCard",
    "VCardContact",
    "VCardDate",
    "VCardError",
    "VCardExportResult",
    "VCardImportResult",
    "VCardPoint",
    "VCardProperty",
    "VCardService",
    "VCardText",
]
