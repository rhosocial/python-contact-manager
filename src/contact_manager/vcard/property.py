# src/contact_manager/vcard/property.py
"""One content line of a vCard: ``[group.]NAME;PARAM=value:value``.

The value is kept exactly as it appeared in the text.  Different properties
carry different value types -- text, URI, date, structured text -- so decoding
at parse time would either guess or force one interpretation on all of them.
The typed accessors decode on demand, and :meth:`VCardProperty.to_line`
reproduces the original line for anything that was not touched.
"""

from __future__ import annotations

from typing import Iterable, Mapping, Optional

from .errors import VCardError
from .text import VCardText


class VCardProperty:
    """A parsed property, with its parameters in insertion order."""

    def __init__(
        self,
        name: str,
        value: str = "",
        params: Optional[Mapping[str, Iterable[str]]] = None,
        group: Optional[str] = None,
    ) -> None:
        self.name = name.strip().upper()
        self.value = value
        self.params: dict[str, list[str]] = {
            key.strip().upper(): [str(item) for item in values]
            for key, values in (params or {}).items()
        }
        self.group = group

    def __repr__(self) -> str:
        return f"VCardProperty({self.to_line()!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, VCardProperty):
            return NotImplemented
        return (
            self.name == other.name
            and self.value == other.value
            and self.params == other.params
            and self.group == other.group
        )

    @staticmethod
    def split_outside_quotes(text: str, separator: str) -> list[str]:
        """Split on *separator* except inside a double-quoted section.

        Parameter values may be quoted and may then contain the very
        characters that separate parameters and values, so a plain ``split``
        would cut a quoted value in half.
        """
        parts: list[str] = []
        current: list[str] = []
        quoted = False
        for char in text:
            if char == '"':
                quoted = not quoted
                current.append(char)
            elif char == separator and not quoted:
                parts.append("".join(current))
                current = []
            else:
                current.append(char)
        parts.append("".join(current))
        return parts

    @classmethod
    def parse_line(cls, line: str) -> VCardProperty:
        """Parse one already-unfolded content line."""
        quoted = False
        colon = -1
        for index, char in enumerate(line):
            if char == '"':
                quoted = not quoted
            elif char == ":" and not quoted:
                colon = index
                break
        if colon < 0:
            raise VCardError(f"property line without a value: {line!r}")

        head = line[:colon]
        value = line[colon + 1 :]
        name_part, *param_parts = cls.split_outside_quotes(head, ";")
        group, dot, name = name_part.rpartition(".")
        if not dot:
            group, name = None, name_part
        if not name:
            raise VCardError(f"property line without a name: {line!r}")

        params: dict[str, list[str]] = {}
        for raw in param_parts:
            key, equals, raw_value = raw.partition("=")
            key = key.strip().upper()
            if not key:
                continue
            if not equals:
                # vCard 3.0 style bare parameter (TEL;HOME;VOICE).  The card is
                # rejected elsewhere for being 3.0, but a 4.0 exporter that
                # emits one should still be readable.
                params.setdefault("TYPE", []).append(key)
                continue
            params[key] = [
                VCardText.decode_param(item)
                for item in cls.split_outside_quotes(raw_value, ",")
            ]

        return cls(name=name, value=value, params=params, group=group)

    def text(self) -> str:
        """The whole value, unescaped, as a single TEXT."""
        return VCardText.unescape(self.value)

    def components(self) -> list[str]:
        """The value as unescaped structured components (N, ADR, ORG)."""
        return [VCardText.unescape(item) for item in VCardText.split(self.value, ";")]

    def values(self) -> list[str]:
        """The value as unescaped list items (CATEGORIES)."""
        return [VCardText.unescape(item) for item in VCardText.split(self.value, ",")]

    def param(self, name: str) -> list[str]:
        """Parameter values by name, empty when absent."""
        return list(self.params.get(name.upper(), ()))

    def has_param(self, name: str, value: str) -> bool:
        wanted = value.casefold()
        return any(item.casefold() == wanted for item in self.param(name))

    def to_line(self) -> str:
        """Render back to one unfolded content line."""
        head: list[str] = []
        if self.group:
            head.append(f"{self.group}.")
        head.append(self.name)
        for key, values in self.params.items():
            if not values:
                continue
            encoded = ",".join(VCardText.encode_param(item) for item in values)
            head.append(f";{key}={encoded}")
        return "".join(head) + ":" + self.value
