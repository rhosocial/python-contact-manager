# src/contact_manager/errors.py
"""Exception types shared by the CLI, the MCP server, and the model layer.

Deliberately small.  Credential and account-state failures are named by the
identity library (``rhosocial.user`` raises ``None`` from its verifiers rather
than exceptions, so a surface turns them into its own 401); what is left here is
this service's own vocabulary.
"""

from __future__ import annotations


class ContactManagerError(Exception):
    """Base class for all contact-manager domain errors."""


class Unauthenticated(ContactManagerError):
    """No usable identity in the current context.

    Raised when no verified credential is present.  Never fall back to a default
    identity.
    """


class ConfigurationError(ContactManagerError):
    """The environment describes a deployment this process cannot serve.

    Raised while reading the settings, never per request: a process whose
    identity block names two systems, or that signs browser sessions without a
    secret, cannot answer a single call correctly, and failing at startup is the
    only moment an operator can still fix it.
    """
