"""Format-preserving parsing and rendering of .env files (port of PHP EnvFile).

Unknown lines, empty lines, comments, ``export`` prefixes and the quote style of
existing values are preserved. Quotes only delimit a value; there are no escape
sequences (same rules as the PHP variant, so both read the same files).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ._i18n import t

MAX_VALUE_LENGTH = 65536
_MAX_KEY_LENGTH = 256
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_BAD_VALUE_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_EXPORT_RE = re.compile(r"export\s+(.+)", re.S)
_NEEDS_QUOTES_RE = re.compile(r"""[\s#"'\\]""")
# PHP trim() characters
_TRIM = " \t\n\r\0\x0b"


@dataclass
class EnvEntry:
    """One line: raw text or a variable (key, export prefix, quote style)."""

    content: str
    key: str | None = None
    export: bool = False
    quote: str = ""


def validate_key(key: str) -> None:
    """Letters, digits, '_' and '.', not starting with a digit.

    Raises:
        ValueError: for invalid names.
    """
    if len(key) > _MAX_KEY_LENGTH or not _KEY_RE.fullmatch(key):
        raise ValueError(t("config.invalid_key", key))


def validate_value(key: str, value: str) -> None:
    """No control characters except tab, limited length.

    Raises:
        ValueError: for invalid values (a line break would inject variables).
    """
    if len(value.encode("utf-8")) > MAX_VALUE_LENGTH or _BAD_VALUE_RE.search(value):
        raise ValueError(t("config.invalid_value", key, MAX_VALUE_LENGTH))


def parse(lines: list[str]) -> tuple[dict[str, str], list[EnvEntry]]:
    """Parse lines into key/value pairs and line entries."""
    parsed: dict[str, str] = {}
    entries: list[EnvEntry] = []
    for line in lines:
        trimmed = line.strip(_TRIM)
        if not trimmed or trimmed[0] == "#" or "=" not in line:
            entries.append(EnvEntry(line))
            continue
        key, value = line.split("=", 1)
        key = key.strip(_TRIM)
        export = False
        m = _EXPORT_RE.fullmatch(key)
        if m:
            export = True
            key = m.group(1).strip(_TRIM)
        value = value.strip(_TRIM)
        quote = ""
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            quote = value[0]
            value = value[1:-1]
        parsed[key] = value
        entries.append(EnvEntry(line, key, export, quote))
    return parsed, entries


def format_value(value: str, quote: str) -> str:
    """Quote a value if the original was quoted or if it needs quotes."""
    if not quote and _NEEDS_QUOTES_RE.search(value):
        quote = '"'
    if quote == '"' and '"' in value and "'" not in value:
        quote = "'"
    return quote + value + quote


def _check_line_safe(key: str, value: str) -> None:
    if any(c in value for c in "\r\n\0"):
        raise ValueError(t("config.invalid_value", key, MAX_VALUE_LENGTH))


def render(entries: list[EnvEntry], parsed: dict[str, str]) -> str:
    """Render entries with the values of ``parsed``; new keys are appended.

    Raises:
        ValueError: for values with line breaks or NUL and invalid new keys.
    """
    output: list[str] = []
    written: set[str] = set()
    for entry in entries:
        if entry.key is None or entry.key not in parsed:
            output.append(entry.content)
            continue
        _check_line_safe(entry.key, parsed[entry.key])
        prefix = "export " if entry.export else ""
        output.append(f"{prefix}{entry.key}={format_value(parsed[entry.key], entry.quote)}")
        written.add(entry.key)
    for key, value in parsed.items():
        if key not in written:
            validate_key(key)
            _check_line_safe(key, value)
            output.append(f"{key}={format_value(value, '')}")
    return "\n".join(output) + "\n" if output else ""
