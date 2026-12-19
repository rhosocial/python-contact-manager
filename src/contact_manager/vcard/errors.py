# src/contact_manager/vcard/errors.py
"""Failures of the vCard codec and of its mapping onto the address book."""

from __future__ import annotations


class VCardError(Exception):
    """A card could not be parsed, mapped or found.

    ``code`` is a short protocol-neutral tag that the MCP and CLI adapters map
    to their own vocabulary (a JSON error field, an exit code).  Keeping it on
    the exception means the adapters do not have to guess from the message.
    """

    NOT_FOUND = "NOT_FOUND"
    VALIDATION = "VALIDATION_ERROR"

    def __init__(self, message: str, code: str = VALIDATION) -> None:
        super().__init__(message)
        self.code = code
