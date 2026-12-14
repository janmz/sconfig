"""Format-preserving parsing and rendering of INI files.

Reads the dialect of Python's ``configparser`` with default settings:

* sections ``[name]`` (names are case-sensitive, surrounding blanks are kept as
  part of the name like configparser does);
* options ``key = value`` or ``key: value`` (the first ``=`` or ``:`` delimits;
  keys are case-insensitive and compared in lower case; values are stripped);
* full-line comments starting with ``#`` or ``;`` (inline comments are part of
  the value, as in configparser);
* continuation lines: lines indented deeper than their option line extend the
  value (joined with ``\\n``); an empty line ends the value;
* no escape sequences and no quoting; ``%`` has no special meaning here (read
  such files with sconfig, not with configparser's interpolation).

Duplicate sections or options and options before the first section are errors
(configparser ``strict=True``). Unknown lines, comments, blank lines and the
spacing around delimiters are preserved when the file is written back.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ._i18n import t
from .errors import ConfigError

MAX_VALUE_LENGTH = 65536
_SECTION_RE = re.compile(r"\[(?P<name>.+)\]")
_BAD_VALUE_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# names: no control characters at all and no characters other tools treat as
# line breaks (NEL, LINE/PARAGRAPH SEPARATOR)
_BAD_NAME_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
_KEY_RE = re.compile(r"[^\s=:\[\]#;][^=:\[\]]*")


def _split_option(text: str) -> tuple[str, int] | None:
    """Split ``key = value`` at the first ``=`` or ``:`` (linear time).

    Returns:
        The key without trailing blanks and the index where the value starts
        (after the delimiter and following blanks), or None without delimiter.
    """
    positions = [p for p in (text.find("="), text.find(":")) if p >= 0]
    if not positions:
        return None
    pos = min(positions)
    start = pos + 1
    while start < len(text) and text[start].isspace():
        start += 1
    return text[:pos].rstrip(), start


@dataclass
class IniEntry:
    """One logical line: raw text, a section header or an option (with its
    continuation lines)."""

    lines: list[str]
    section: str | None = None
    key: str | None = None  # lower-case option name
    lead: str = ""  # option line up to the value (key, delimiter, spacing)


@dataclass
class IniDocument:
    """Parsed INI file: values by section and option plus the line entries."""

    values: dict[str, dict[str, str]] = field(default_factory=dict)
    entries: list[IniEntry] = field(default_factory=list)


def _syntax_error(path: str, line_no: int, reason: str) -> ConfigError:
    return ConfigError(t("config.ini_syntax", path, line_no, reason))


def parse(lines: list[str], path: str = "") -> IniDocument:
    """Parse INI lines.

    Raises:
        ConfigError: for duplicate sections/options or options outside a section.
    """
    doc = IniDocument()
    section: str | None = None
    option: IniEntry | None = None
    option_indent = 0
    for no, line in enumerate(lines, start=1):
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if not stripped:
            option = None
            doc.entries.append(IniEntry([line]))
            continue
        if stripped[0] in "#;":
            # full-line comment (also when indented, as in configparser)
            doc.entries.append(IniEntry([line]))
            continue
        if option is not None and indent > option_indent:
            assert section is not None and option.key is not None
            option.lines.append(line)
            current = doc.values[section][option.key]
            doc.values[section][option.key] = f"{current}\n{stripped}" if current else stripped
            continue
        option = None
        m = _SECTION_RE.fullmatch(stripped)
        if m:
            section = m.group("name")
            if _BAD_NAME_RE.search(section):
                raise _syntax_error(path, no, "control character in section name")
            if section in doc.values:
                raise _syntax_error(path, no, f"duplicate section [{section}]")
            doc.values[section] = {}
            doc.entries.append(IniEntry([line], section=section))
            continue
        split = _split_option(stripped)
        if split is None or not split[0]:
            raise _syntax_error(path, no, "expected [section], key = value or comment")
        if section is None:
            raise _syntax_error(path, no, "option outside a section")
        raw_key, value_start = split
        if _BAD_NAME_RE.search(raw_key):
            raise _syntax_error(path, no, "control character in option name")
        key = raw_key.lower()
        if key in doc.values[section]:
            raise _syntax_error(path, no, f"duplicate option {key!r} in [{section}]")
        value = stripped[value_start:].strip()
        lead = line[: len(line) - len(line.lstrip())] + stripped[:value_start]
        option = IniEntry([line], section=section, key=key, lead=lead)
        option_indent = indent
        doc.values[section][key] = value
        doc.entries.append(option)
    return doc


def validate_key(key: str) -> None:
    """Option names: no delimiters, brackets, control characters or surrounding blanks.

    Raises:
        ValueError: for invalid names.
    """
    if (
        len(key) > 256
        or key != key.strip()
        or not _KEY_RE.fullmatch(key)
        or _BAD_NAME_RE.search(key)
    ):
        raise ValueError(t("config.invalid_key", key))


def validate_section(name: str) -> None:
    """Section names: not empty, no ']' and no line breaks or blanks at the ends.

    Raises:
        ValueError: for invalid names.
    """
    if not name or name != name.strip() or "]" in name or _BAD_NAME_RE.search(name):
        raise ValueError(t("config.invalid_key", name))


def validate_value(key: str, value: str) -> None:
    """No control characters except tab, no blanks at the ends (they would be
    stripped on reading), limited length.

    Raises:
        ValueError: for values that would not be read back unchanged.
    """
    if (
        len(value.encode("utf-8")) > MAX_VALUE_LENGTH
        or _BAD_VALUE_RE.search(value)
        or value != value.strip()
    ):
        raise ValueError(t("config.invalid_value", key, MAX_VALUE_LENGTH))


def render(doc: IniDocument) -> str:
    """Render the document; changed values replace their lines, new options are
    added at the end of their section, new sections at the end of the file.

    Raises:
        ValueError: for changed or new values that cannot be written as one line.
    """
    output: list[str] = []
    written: set[tuple[str, str]] = set()
    seen_sections: set[str] = set()
    # index of the last option or header line per section, for insertions
    insert_after: dict[str, int] = {}

    original: dict[tuple[str, str], str] = {}
    for entry in doc.entries:
        if entry.key is not None and entry.section is not None:
            first = entry.lines[0].strip()
            split = _split_option(first)
            value = first[split[1]:].strip() if split else ""
            for cont in entry.lines[1:]:
                value = f"{value}\n{cont.strip()}" if value else cont.strip()
            original[(entry.section, entry.key)] = value

    for entry in doc.entries:
        if entry.section is not None and entry.key is None:
            seen_sections.add(entry.section)
            output.append(entry.lines[0])
            insert_after[entry.section] = len(output) - 1
            continue
        if entry.key is None or entry.section is None:
            output.extend(entry.lines)
            continue
        values = doc.values.get(entry.section, {})
        if entry.key not in values:
            continue  # option removed
        value = values[entry.key]
        written.add((entry.section, entry.key))
        if value == original.get((entry.section, entry.key)):
            output.extend(entry.lines)
        else:
            validate_value(entry.key, value)
            output.append(entry.lead + value)
        insert_after[entry.section] = len(output) - 1

    # new options of existing sections: inserted after the section's last option
    # (from the back, so that earlier indices stay valid)
    insertions: dict[int, list[str]] = {}
    appended: list[str] = []
    for section, values in doc.values.items():
        new_lines = []
        for key, value in values.items():
            if (section, key) not in written:
                validate_key(key)
                validate_value(key, value)
                new_lines.append(f"{key} = {value}")
        if section in seen_sections:
            if new_lines:
                insertions[insert_after[section]] = new_lines
            continue
        validate_section(section)
        if (appended or output) and (appended or output)[-1].strip():
            appended.append("")
        appended.extend([f"[{section}]", *new_lines])
    for index in sorted(insertions, reverse=True):
        output[index + 1:index + 1] = insertions[index]
    output.extend(appended)
    return "\n".join(output) + "\n" if output else ""
