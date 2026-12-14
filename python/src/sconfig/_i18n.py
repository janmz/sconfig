"""Translations of the library messages (same texts as Go and PHP).

The built-in translations are copies of the repository's ``locales/*.json``
(kept byte-identical by a test). The password marker is always taken from the
built-in texts.
"""

from __future__ import annotations

import json
import os
import re
from importlib import resources

_MAX_FILE_SIZE = 1048576
_builtin: dict[str, dict[str, str]] | None = None
_language: str | None = None


def _load() -> dict[str, dict[str, str]]:
    global _builtin
    if _builtin is None:
        result: dict[str, dict[str, str]] = {}
        folder = resources.files("sconfig").joinpath("locales")
        for lang in ("en", "de"):
            data = folder.joinpath(f"{lang}.json").read_bytes()[:_MAX_FILE_SIZE]
            messages = json.loads(data.decode("utf-8"))
            result[lang] = {k: v for k, v in messages.items() if isinstance(v, str)}
        _builtin = result
    return _builtin


def detect_language() -> str:
    """Language from LC_ALL > LC_MESSAGES > LANG ('de' or 'en', same as Go/PHP)."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "")
        if value:
            return "de" if value.lower().startswith("de") else "en"
    return "en"


def get_language() -> str:
    global _language
    if _language is None:
        _language = detect_language()
    return _language


def set_language(lang: str) -> None:
    """Set the message language ('en' or 'de')."""
    global _language
    _language = lang


def builtin_text(key: str, lang: str | None = None) -> str:
    """Built-in text of a key in the given (default: current) language."""
    texts = _load()
    lang = lang or get_language()
    return texts.get(lang, {}).get(key) or texts["en"].get(key) or key


_GO_VERB = re.compile(r"%v")


def t(key: str, *args: object) -> str:
    """Translate a key and format Go/PHP style placeholders (%s, %d, %v)."""
    text = builtin_text(key)
    if not args:
        return text
    fmt = _GO_VERB.sub("%s", text)
    try:
        return fmt % args
    except (TypeError, ValueError):
        return text + ": " + ", ".join(str(a) for a in args)
