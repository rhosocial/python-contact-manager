# src/contact_manager/vcard/text.py
"""RFC 6350 text rules: value escaping, unfolding and 75-octet folding.

These three transformations are byte-level concerns that every other module in
the package depends on, so they live in one class instead of being spread over
the parser, the writer and the mapper -- a second copy of the escaping table is
exactly how a value ends up double-escaped.
"""

from __future__ import annotations

from typing import ClassVar


class VCardText:
    """Escaping (RFC 6350 §3.4), parameter quoting (§3.3) and folding (§3.2)."""

    #: §3.2: lines SHOULD be folded at 75 octets, excluding the line break.
    FOLD_LIMIT = 75

    #: §3.2: the physical line separator of a vCard stream is CRLF.
    LINE_BREAK = "\r\n"

    #: Reverse of :meth:`escape`.  ``:`` is accepted because vCard 3.0
    #: exporters escape it; vCard 4.0 no longer requires that.
    UNESCAPE: ClassVar[dict[str, str]] = {
        "\\": "\\",
        ";": ";",
        ",": ",",
        "n": "\n",
        "N": "\n",
        ":": ":",
    }

    #: Characters RFC 6350 §3.3 excludes from an unquoted parameter value.
    UNSAFE_PARAM = frozenset(',;:"')

    @classmethod
    def escape(cls, value: str) -> str:
        """Escape a TEXT value: backslash, semicolon, comma and newline.

        The colon is deliberately not escaped -- vCard 4.0 dropped the 3.0
        rule -- and neither is the double quote, which only has meaning in
        parameter values.
        """
        normalized = value.replace("\r\n", "\n").replace("\r", "\n")
        out: list[str] = []
        for char in normalized:
            if char == "\\":
                out.append("\\\\")
            elif char == ";":
                out.append("\\;")
            elif char == ",":
                out.append("\\,")
            elif char == "\n":
                out.append("\\n")
            else:
                out.append(char)
        return "".join(out)

    @classmethod
    def unescape(cls, value: str) -> str:
        """Decode the escapes :meth:`escape` produces.

        An unrecognised escape keeps the character and drops the backslash,
        which is what RFC 6350 §3.4 specifies; a trailing lone backslash is
        kept as-is rather than silently discarded.
        """
        out: list[str] = []
        index = 0
        while index < len(value):
            char = value[index]
            if char != "\\" or index + 1 >= len(value):
                out.append(char)
                index += 1
                continue
            out.append(cls.UNESCAPE.get(value[index + 1], value[index + 1]))
            index += 2
        return "".join(out)

    @classmethod
    def split(cls, value: str, separator: str) -> list[str]:
        """Split on *unescaped* separators, leaving the escapes in place.

        Used for both structured values (``;``) and list values (``,``).  The
        caller unescapes each part afterwards, so ``a\\;b;c`` becomes
        ``["a\\\\;b", "c"]`` and then ``["a;b", "c"]``.
        """
        parts: list[str] = []
        current: list[str] = []
        escaped = False
        for char in value:
            if escaped:
                current.append(char)
                escaped = False
            elif char == "\\":
                current.append(char)
                escaped = True
            elif char == separator:
                parts.append("".join(current))
                current = []
            else:
                current.append(char)
        parts.append("".join(current))
        return parts

    @classmethod
    def fold(cls, line: str, limit: int = FOLD_LIMIT) -> str:
        """Fold one logical line into physical lines of at most *limit* octets.

        Octets, not characters: a UTF-8 code point is up to four bytes, so
        counting characters overflows the limit for exactly the names an
        address book is full of.  A character is never split across lines --
        that would leave an invalid UTF-8 sequence on one of them.
        """
        if limit < 2 or len(line.encode("utf-8")) <= limit:
            return line
        chunks: list[str] = []
        current: list[str] = []
        size = 0
        budget = limit
        for char in line:
            width = len(char.encode("utf-8"))
            if current and size + width > budget:
                chunks.append("".join(current))
                current = [char]
                size = width
                # A continuation line starts with one space, and that space is
                # part of its octet budget.
                budget = limit - 1
            else:
                current.append(char)
                size += width
        chunks.append("".join(current))
        return (cls.LINE_BREAK + " ").join(chunks)

    @classmethod
    def unfold(cls, text: str) -> list[str]:
        """Return the logical lines of *text*.

        Accepts LF as well as CRLF.  RFC 6350 mandates CRLF, but a card that
        travelled through a text editor or a Unix pipe arrives with LF, and
        rejecting it would fail on something that is otherwise readable.
        """
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if normalized.startswith("\ufeff"):
            # A .vcf saved by some Windows tools starts with a UTF-8 BOM, and
            # the BOM would otherwise become part of the first property name.
            normalized = normalized[1:]
        logical: list[str] = []
        for line in normalized.split("\n"):
            if line[:1] in (" ", "\t") and logical:
                logical[-1] += line[1:]
            else:
                logical.append(line)
        return logical

    @classmethod
    def encode_param(cls, value: str) -> str:
        """Render one parameter value, quoting and caret-escaping as needed."""
        encoded = value.replace("^", "^^").replace("\n", "^n").replace('"', "^'")
        if any(char in cls.UNSAFE_PARAM or char.isspace() for char in value):
            return f'"{encoded}"'
        return encoded

    @classmethod
    def decode_param(cls, value: str) -> str:
        """Inverse of :meth:`encode_param`, including RFC 6868 carets."""
        text = value.strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1]
        out: list[str] = []
        index = 0
        while index < len(text):
            char = text[index]
            if char == "^" and index + 1 < len(text):
                following = text[index + 1]
                out.append({"n": "\n", "'": '"', "^": "^"}.get(following, following))
                index += 2
            else:
                out.append(char)
                index += 1
        return "".join(out)
