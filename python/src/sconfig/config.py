"""Loading and saving of config files with transparent password encryption.

Password pairs:

* ``.env`` (same as PHP): ``<NAME>_PASSWORD`` and ``<NAME>_SECURE_PASSWORD``
  (case-insensitive); field (AAD) = ``<NAME>``. Files are interchangeable with
  the PHP variant.
* INI: per section ``password``/``secure_password`` and
  ``<name>_password``/``<name>_secure_password``; the AAD contains section and
  name unchanged (:func:`_crypto.ini_aad`), so a value cannot be moved to
  another section or key, not even one that differs only in case or ``_``.

On load a plaintext password is encrypted (v3) into the secure field and
replaced by a marker text in the file; v2 values and v3 values with fewer
sources than available are re-encrypted. In memory the plaintext is available.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from . import _crypto, _fileio, envfile, inifile
from ._i18n import builtin_text, t
from .errors import ConfigError, InvalidCiphertextError

_api_lock = threading.RLock()

_ENV_PASSWORD_RE = re.compile(r"(.+)_PASSWORD", re.I)
_ENV_SECURE_RE = re.compile(r"(.+)_SECURE_PASSWORD", re.I)
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class _Pair:
    plain: str  # key of the plaintext/marker field
    secure: str  # key of the encrypted field
    field: str | bytes  # field name (.env) or ready AAD (INI) bound into the ciphertext
    label: str  # name in messages


def password_marker() -> str:
    """Marker text written into password fields (current language)."""
    return builtin_text("config.password_message")


def _is_marker(value: str) -> bool:
    return bool(value) and value in (
        password_marker(),
        builtin_text("config.password_message", "en"),
        builtin_text("config.password_message", "de"),
    )


def _env_pairs(values: dict[str, str]) -> list[_Pair]:
    prefixes: dict[str, None] = {}
    for key in values:
        m = _ENV_SECURE_RE.fullmatch(key)
        if m:
            prefixes[m.group(1)] = None
            continue
        m = _ENV_PASSWORD_RE.fullmatch(key)
        if m:
            prefixes[m.group(1)] = None
    return [_Pair(f"{p}_PASSWORD", f"{p}_SECURE_PASSWORD", p, p) for p in prefixes]


def _ini_pairs(section: str, values: dict[str, str]) -> list[_Pair]:
    prefixes: dict[str, None] = {}
    for key in values:
        if key in ("password", "secure_password"):
            prefixes[""] = None
        elif key.endswith("_secure_password"):
            prefixes[key[: -len("_secure_password")]] = None
        elif key.endswith("_password"):
            prefixes[key[: -len("_password")]] = None
    pairs = []
    for p in prefixes:
        aad = _crypto.ini_aad(section, p)
        if p:
            pairs.append(_Pair(f"{p}_password", f"{p}_secure_password", aad, f"[{section}] {p}"))
        else:
            pairs.append(_Pair("password", "secure_password", aad, f"[{section}]"))
    return pairs


def _decrypt_value(pair: _Pair, value: str) -> str:
    try:
        return _crypto.decrypt(value, pair.field)
    except InvalidCiphertextError as exc:
        raise ConfigError(t("config.encrypted_password_invalid", pair.label, exc)) from exc
    except ConfigError as exc:
        raise ConfigError(t("config.decrypt_failed", pair.label, exc)) from exc


def _encrypt_passwords(values: dict[str, str], pairs: list[_Pair]) -> bool:
    """Encrypt plaintext passwords and migrate/upgrade secure values (in place)."""
    changed = False
    for pair in pairs:
        value = values.get(pair.plain, "")
        secure = values.get(pair.secure, "")
        if _is_marker(value):
            if not secure:
                raise ConfigError(t("config.secure_password_missing", pair.label))
            if _crypto.needs_upgrade(secure):
                plain = _decrypt_value(pair, secure)
                try:
                    values[pair.secure] = _crypto.encrypt(plain, pair.field)
                    changed = True
                except ConfigError:
                    pass  # keep the readable old value until a v3 identity exists
            continue
        if value:
            values[pair.secure] = _crypto.encrypt(value, pair.field)
            values[pair.plain] = password_marker()
            changed = True
    return changed


def _decrypt_passwords(values: dict[str, str], pairs: list[_Pair]) -> None:
    """Replace markers by the decrypted plaintext (in place)."""
    for pair in pairs:
        current = values.get(pair.plain, "")
        if current and not _is_marker(current):
            continue  # plaintext already in memory
        secure = values.get(pair.secure, "")
        if not secure:
            if _is_marker(current):
                raise ConfigError(t("config.secure_password_missing", pair.label))
            continue
        values[pair.plain] = _decrypt_value(pair, secure)


def _to_bool(value: str, default: bool | None) -> bool | None:
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    return default


class IniConfig:
    """Loaded INI file; values are returned decrypted."""

    def __init__(self, path: str, doc: inifile.IniDocument, values: dict[str, dict[str, str]]) -> None:
        self.path = path
        self._doc = doc
        self._values = values
        # secure values as loaded, to keep them on save() if the password is unchanged
        self._loaded_secure: dict[tuple[str, str], tuple[str, str]] = {}

    def sections(self) -> list[str]:
        return list(self._values)

    def has(self, section: str, key: str) -> bool:
        return key.lower() in self._values.get(section, {})

    def get(self, section: str, key: str, default: str | None = None) -> str | None:
        """Value (passwords decrypted) or ``default``."""
        return self._values.get(section, {}).get(key.lower(), default)

    def get_int(self, section: str, key: str, default: int | None = None) -> int | None:
        value = self.get(section, key)
        try:
            return int(value) if value is not None else default
        except ValueError:
            return default

    def get_bool(self, section: str, key: str, default: bool | None = None) -> bool | None:
        value = self.get(section, key)
        return default if value is None else _to_bool(value, default)

    def items(self, section: str) -> dict[str, str]:
        return dict(self._values.get(section, {}))

    def set(self, section: str, key: str, value: str) -> None:
        """Set a value in memory; :meth:`save` writes it (passwords encrypted).

        Raises:
            ValueError: for invalid section names, keys or values.
        """
        inifile.validate_section(section)
        inifile.validate_key(key)
        inifile.validate_value(key, value)
        self._values.setdefault(section, {})[key.lower()] = value

    def save(self, path: str | None = None, *, clean: bool = False) -> None:
        """Write all values to ``path`` (default: the loaded file).

        Passwords are encrypted unless ``clean`` is true (plaintext, use with care).

        Raises:
            ConfigError: if the file cannot be written.
        """
        with _api_lock:
            target = _fileio.resolve_path(path) if path else self.path
            _crypto.set_file(target)
            doc = (
                inifile.parse(_fileio.read_lines(target), target)
                if os.path.exists(target)
                else inifile.IniDocument()
            )
            same_file = target == self.path
            for section, values in self._values.items():
                current = {k: v for k, v in values.items()}
                if not clean and same_file:
                    for pair in _ini_pairs(section, current):
                        kept = self._loaded_secure.get((section, pair.secure))
                        if kept and current.get(pair.plain) == kept[1]:
                            current[pair.plain] = password_marker()
                            current[pair.secure] = kept[0]
                if not clean:
                    _encrypt_passwords(current, _ini_pairs(section, current))
                    if same_file:
                        for pair in _ini_pairs(section, current):
                            if current.get(pair.secure) and pair.plain in values:
                                self._loaded_secure[(section, pair.secure)] = (
                                    current[pair.secure], values[pair.plain]
                                )
                doc.values.setdefault(section, {}).update(current)
            _fileio.write_atomic(target, inifile.render(doc))


def load_ini(path: str, *, clean: bool = False) -> IniConfig:
    """Load an INI file, encrypt plaintext passwords in it and return the values.

    A missing file is created empty. With ``clean`` the file is written back
    with decrypted passwords (use with care).

    Raises:
        ConfigError: if the file cannot be read, decrypted or written.
    """
    with _api_lock:
        resolved = _fileio.resolve_path(path)
        if not os.path.exists(resolved):
            _fileio.write_atomic(resolved, "")
        _crypto.set_file(resolved)
        doc = inifile.parse(_fileio.read_lines(resolved), resolved)
        changed = False
        for section, values in doc.values.items():
            pairs = _ini_pairs(section, values)
            if clean:
                _decrypt_passwords(values, pairs)
                changed = True
            else:
                changed = _encrypt_passwords(values, pairs) or changed
        if changed:
            _fileio.write_atomic(resolved, inifile.render(doc))
        plain: dict[str, dict[str, str]] = {}
        loaded_secure: dict[tuple[str, str], tuple[str, str]] = {}
        for section, values in doc.values.items():
            plain[section] = dict(values)
            pairs = _ini_pairs(section, values)
            _decrypt_passwords(plain[section], pairs)
            for pair in pairs:
                secure = values.get(pair.secure, "")
                if secure and _is_marker(values.get(pair.plain, "")):
                    loaded_secure[(section, pair.secure)] = (secure, plain[section][pair.plain])
        cfg = IniConfig(resolved, doc, plain)
        cfg._loaded_secure = loaded_secure
        return cfg


class EnvConfig:
    """Loaded .env file; values are returned decrypted."""

    def __init__(self, path: str, values: dict[str, str], export: Callable[[str, str], None]) -> None:
        self.path = path
        self._values = values
        self._export = export

    def __contains__(self, key: object) -> bool:
        return key in self._values

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def get(self, key: str, default: str | None = None) -> str | None:
        """Loaded or set value, else the process environment, else ``default``."""
        if key in self._values:
            return self._values[key]
        return os.environ.get(key, default)

    def as_dict(self) -> dict[str, str]:
        return dict(self._values)

    def set(self, key: str, value: str) -> None:
        """Set a value in memory (and the environment, if exported); see :meth:`save`.

        Raises:
            ValueError: for invalid names or values.
        """
        envfile.validate_key(key)
        envfile.validate_value(key, value)
        self._values[key] = value
        self._export(key, value)

    def save(self, path: str | None = None, *, clean: bool = False) -> None:
        """Write all values to ``path`` (default: the loaded file); passwords are
        encrypted unless ``clean`` is true.

        Raises:
            ConfigError: if the file cannot be written.
        """
        with _api_lock:
            target = _fileio.resolve_path(path) if path else self.path
            _crypto.set_file(target)
            parsed: dict[str, str] = {}
            entries: list[envfile.EnvEntry] = []
            if os.path.exists(target):
                parsed, entries = envfile.parse(_fileio.read_lines(target))
            parsed.update(self._values)
            if not clean:
                _encrypt_passwords(parsed, _env_pairs(parsed))
            _fileio.write_atomic(target, envfile.render(entries, parsed))


def load_env(
    path: str,
    *,
    export: bool = False,
    export_passwords: bool = False,
    override: bool = False,
    clean: bool = False,
) -> EnvConfig:
    """Load a .env file (format of the PHP variant), encrypt plaintext passwords
    in it and return the values.

    Args:
        export: also write the values to ``os.environ``.
        export_passwords: export decrypted passwords too (inherited by child processes).
        override: overwrite variables that already exist in ``os.environ``.
        clean: write the file back with decrypted passwords (use with care).

    Raises:
        ConfigError: if the file cannot be read, decrypted or written.
    """

    def do_export(key: str, value: str) -> None:
        if not export:
            return
        is_password = bool(_ENV_PASSWORD_RE.fullmatch(key)) and not _ENV_SECURE_RE.fullmatch(key)
        if is_password and not export_passwords:
            return
        if override or key not in os.environ:
            os.environ[key] = value

    with _api_lock:
        resolved = _fileio.resolve_path(path)
        if not os.path.exists(resolved):
            _fileio.write_atomic(resolved, "")
        _crypto.set_file(resolved)
        parsed, entries = envfile.parse(_fileio.read_lines(resolved))
        pairs = _env_pairs(parsed)
        if clean:
            _decrypt_passwords(parsed, pairs)
            changed = True
        else:
            changed = _encrypt_passwords(parsed, pairs)
        if changed:
            _fileio.write_atomic(resolved, envfile.render(entries, parsed))
        values = dict(parsed)
        _decrypt_passwords(values, pairs)
        for key, value in values.items():
            do_export(key, value)
        return EnvConfig(resolved, values, do_export)
