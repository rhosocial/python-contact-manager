"""contact-manager — a multi-user address book exposed over MCP and CLI.

Every request carries a bearer token, and every query is scoped to the user that
token resolves to. See ``AGENTS.md`` for the rules that keep it that way.
"""

__version__ = "0.1.0"
