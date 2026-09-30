"""Exception types shared by the CLI, the MCP server, and the model layer."""

from __future__ import annotations


class ContactManagerError(Exception):
    """Base class for all contact-manager domain errors."""


class Unauthenticated(ContactManagerError):
    """No usable identity in the current context.

    Raised when no verified token is present, or the token does not resolve to
    a user. Never fall back to a default identity.
    """


class AccountClosed(ContactManagerError):
    """The owning user exists but is deactivated (``is_active = false``)."""


class UsernameTaken(ContactManagerError):
    """Account creation collided with an existing username."""
