"""Line-oriented TOML editing that preserves comments.

Axiomant's config file is heavily commented, and a full TOML round-trip
would throw those comments away. This module therefore edits the file
*in place*: only the lines it is asked to change are rewritten; everything
else (comments, blank lines, other tables) is preserved verbatim.

Operations:

- ``set_key`` / ``unset_key``       plain ``[table]`` sections
- ``append_array_table``            add a ``[[mcp.servers]]`` entry
- ``remove_array_table``            delete an entry by one of its keys
- ``set_in_array_table``            change one key inside one entry

It understands enough TOML for the files axiomant writes: table headers,
``key = value`` lines, trailing ``#`` comments and multi-line basic strings.
"""

from __future__ import annotations

import re

_HEADER_RE = re.compile(r"^\s*(\[\[?)([A-Za-z0-9_.\-]+)(\]\]?)\s*(#.*)?$")
_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_\-]+)\s*=(.*)$")


def _header_match(line: str):
    return _HEADER_RE.match(line)


def _header_name(line: str) -> str:
    m = _header_match(line)
    return m.group(2).strip() if m else ""


def _is_array_header(line: str) -> bool:
    return line.strip().startswith("[[")


def _extract_scalar(raw: str) -> str:
    """Best-effort scalar extraction from the right-hand side of ``key = raw``.

    String literals are unquoted (with escape handling); bare tokens end at
    the first whitespace or ``#``. Used to compare values such as the
    ``name`` of an MCP server entry.
    """
    raw = raw.strip()
    if raw[:1] in ('"', "'"):
        quote = raw[0]
        i = 1
        out: list[str] = []
        while i < len(raw):
            ch = raw[i]
            if ch == "\\" and quote == '"' and i + 1 < len(raw):
                nxt = raw[i + 1]
                out.append({"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}.get(nxt, nxt))
                i += 2
                continue
            if ch == quote:
                break
            out.append(ch)
            i += 1
        return "".join(out)
    return re.split(r"[\s#]", raw, maxsplit=1)[0]


class TomlEditor:
    """Edits TOML text line-by-line, preserving everything it does not touch."""

    def __init__(self, text: str):
        self._lines = text.splitlines()

    # -- sections --------------------------------------------------------------

    def _find_section(self, section: str) -> int:
        """Index of the ``[section]`` header line (single bracket), or -1."""
        for i, line in enumerate(self._lines):
            m = _header_match(line)
            if m and not _is_array_header(line) and m.group(2).strip() == section:
                return i
        return -1

    def _section_end(self, start: int) -> int:
        """First line after the section beginning at ``start`` (exclusive)."""
        for i in range(start + 1, len(self._lines)):
            if _header_match(self._lines[i]):
                return i
        return len(self._lines)

    def _array_blocks(self, header: str) -> list[tuple[int, int]]:
        """(start, end) line ranges of every ``[[header]]`` block."""
        blocks: list[tuple[int, int]] = []
        starts = [
            i for i, line in enumerate(self._lines)
            if _is_array_header(line) and _header_name(line) == header
        ]
        for start in starts:
            end = len(self._lines)
            for i in range(start + 1, len(self._lines)):
                if _header_match(self._lines[i]):
                    end = i
                    break
            blocks.append((start, end))
        return blocks

    # -- keys --------------------------------------------------------------------

    def _find_key(self, start: int, end: int, key: str) -> tuple[int, int] | None:
        """(first, last) line indices of ``key`` between ``start`` and ``end``.

        Handles multi-line basic strings (``\"\"\"...\"\"\"``) so a key whose
        value spans lines is replaced/deleted as a whole, and skips over
        multi-line values belonging to other keys.
        """
        i = start + 1
        while i < end:
            m = _KEY_RE.match(self._lines[i])
            if m:
                name = m.group(1)
                value = m.group(2).strip()
                multiline = value.startswith('"""') or value.startswith("'''")
                if name == key:
                    if multiline:
                        delim = value[:3]
                        j = i + 1
                        while j < end and delim not in self._lines[j]:
                            j += 1
                        return i, min(j, end - 1)
                    return i, i
                if multiline:
                    # skip the whole multi-line value of some other key
                    delim = value[:3]
                    if value.count(delim) < 2:  # opening delimiter only
                        j = i + 1
                        while j < end and delim not in self._lines[j]:
                            j += 1
                        i = j + 1
                        continue
            i += 1
        return None

    # -- public API ---------------------------------------------------------------

    def set_key(self, section: str, key: str, toml_value: str) -> None:
        """Set ``key = toml_value`` inside ``[section]``.

        Replaces an existing line (multi-line values included), inserts a new
        line right below the section header, or appends a fresh ``[section]``
        when the table does not exist yet.
        """
        idx = self._find_section(section)
        line = f"{key} = {toml_value}"
        if idx == -1:
            if self._lines and self._lines[-1].strip():
                self._lines.append("")
            self._lines.append(f"[{section}]")
            self._lines.append(line)
            return
        found = self._find_key(idx, self._section_end(idx), key)
        if found:
            self._lines[found[0]:found[1] + 1] = [line]
        else:
            self._lines.insert(idx + 1, line)

    def unset_key(self, section: str, key: str) -> bool:
        """Delete ``key`` from ``[section]``. Returns True when it existed."""
        idx = self._find_section(section)
        if idx == -1:
            return False
        found = self._find_key(idx, self._section_end(idx), key)
        if not found:
            return False
        del self._lines[found[0]:found[1] + 1]
        return True

    def append_array_table(self, header: str, fields: list[tuple[str, str]]) -> None:
        """Append a ``[[header]]`` block with the given ``key = value`` lines."""
        if self._lines and self._lines[-1].strip():
            self._lines.append("")
        self._lines.append(f"[[{header}]]")
        for key, value in fields:
            self._lines.append(f"{key} = {value}")

    def remove_array_table(self, header: str, match_key: str, match_value: str) -> bool:
        """Delete the ``[[header]]`` block whose ``match_key`` equals ``match_value``."""
        for start, end in reversed(self._array_blocks(header)):
            hit = False
            for i in range(start + 1, end):
                m = _KEY_RE.match(self._lines[i])
                if m and m.group(1) == match_key and _extract_scalar(m.group(2)) == match_value:
                    hit = True
                    break
            if hit:
                del self._lines[start:end]
                # tidy up a blank line left dangling directly above
                if 0 < start <= len(self._lines) and not self._lines[start - 1].strip():
                    del self._lines[start - 1]
                return True
        return False

    def set_in_array_table(
        self, header: str, key: str, toml_value: str, match_key: str, match_value: str
    ) -> bool:
        """Set ``key`` inside the ``[[header]]`` block matching ``match_key``.

        Returns True when the block (and with it the key) was found.
        """
        for start, end in self._array_blocks(header):
            matched = False
            for i in range(start + 1, end):
                m = _KEY_RE.match(self._lines[i])
                if m and m.group(1) == match_key and _extract_scalar(m.group(2)) == match_value:
                    matched = True
                    break
            if not matched:
                continue
            found = self._find_key(start, end, key)
            line = f"{key} = {toml_value}"
            if found:
                self._lines[found[0]:found[1] + 1] = [line]
            else:
                self._lines.insert(end, line)
            return True
        return False

    def text(self) -> str:
        return "\n".join(self._lines) + ("\n" if self._lines else "")
