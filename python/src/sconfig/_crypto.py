"""Encryption and decryption of secure password values (port of PHP Crypto).

New values use the v3 format ``v3:<source names>:`` + base64(iv | ct | tag) with
the key from the machine identity (including the fsid of the current config
file, see :func:`set_file`) and the field name as additional authenticated data.
v2 values (same layout, prefix ``v2:``) are decrypted and migrated to v3.
Legacy v1 values (before 3.0.0) are not supported by the Python variant: they
must be migrated once with the Go or PHP variant (or entered again in plaintext).
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import os
import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import _fileio, _warnings
from . import _identity as ident
from ._i18n import t
from .errors import CommandTimeoutError, ConfigError, InvalidCiphertextError

V2_PREFIX = "v2:"
V3_PREFIX = "v3:"
_IV_LENGTH = 12
_TAG_LENGTH = 16
_MAX_B64_LENGTH = 4096
_AAD_PREFIX = "sconfig:"
_INI_AAD_PREFIX = b"sconfig-ini:"
_MAX_SOURCE_NAMES = 8
_MAX_NAMES_LENGTH = 256
_KEY_FILE_MIN = 16
_KEY_FILE_MAX = 4096
_KEY_FILE_NEW = 32

_V2_SOURCES = (
    ident.SOURCE_MACHINE_GUID, ident.SOURCE_SMBIOS_UUID, ident.SOURCE_MACHINE_ID,
    ident.SOURCE_IOPLATFORM_UUID, ident.SOURCE_HOST_UUID, ident.SOURCE_KEY_FILE,
    ident.SOURCE_OVERRIDE,
)
_V3_EXTRA_SOURCES = (ident.SOURCE_HOSTNAME, ident.SOURCE_MACHTYPE, ident.SOURCE_FSID)
_STRONG_SOURCES = _V2_SOURCES
_NAME_RE = re.compile(r"[a-z0-9]{1,32}")


class _State:
    """Settings and caches (module singleton; callers serialize access)."""

    def __init__(self) -> None:
        self.hardware_id_override: int | None = None
        self.key_file_value: str | None = None
        self.allow_weak_identity = False
        self.exclude_hostname = False
        self.exclude_fsid = False
        self.reset()

    def reset(self) -> None:
        self.sources: dict[str, str] | None = None
        self.sources_error: ConfigError | None = None
        self.fsid = ""
        self.fsid_cache: dict[str, str] = {}
        self.keys: dict[str, bytes] = {}
        self.weak_warned = False
        self.fsid_warned = False


_state = _State()


def set_hardware_id_override(value: int | None) -> None:
    """Tests only: replace the machine identity by the single source "override"."""
    _state.hardware_id_override = value
    _state.reset()


def set_allow_weak_identity(allow: bool) -> None:
    _state.allow_weak_identity = allow


def set_use_hostname(use: bool) -> None:
    _state.exclude_hostname = not use


def set_use_file_system_id(use: bool) -> None:
    _state.exclude_fsid = not use


def set_key_file(path: str | None) -> None:
    """Use a secret key file as source "keyfile" (None removes it); a missing file
    is created with 32 random bytes and permissions 0600."""
    value = None
    if path is not None:
        try:
            value = _read_or_create_key_file(path)
        except OSError as exc:
            raise ConfigError(t("config.keyfile_invalid", path, exc)) from exc
    _state.key_file_value = value
    _state.sources = None
    _state.sources_error = None
    _state.keys = {}


def set_file(path: str) -> None:
    """Select the config file whose file system ID is used as source "fsid"."""
    _state.fsid = ""
    if _state.hardware_id_override is not None:
        return
    if path not in _state.fsid_cache:
        try:
            _state.fsid_cache[path] = ident.file_system_id(path)
        except CommandTimeoutError as exc:
            raise ConfigError(f"{t('config.hardware_id_failed')}: {exc}") from exc
    _state.fsid = _state.fsid_cache[path]
    if not _state.fsid and not _state.exclude_fsid and not _state.fsid_warned:
        _state.fsid_warned = True
        _warnings.emit(t("config.warn_no_fsid", path))


def reset() -> None:
    """Forget all derived keys and cached identity values."""
    _state.reset()


def is_v2(value: str) -> bool:
    return value.startswith(V2_PREFIX)


def is_v3(value: str) -> bool:
    return value.startswith(V3_PREFIX)


def is_legacy(value: str) -> bool:
    return not is_v2(value) and not is_v3(value)


def field_aad(field: str) -> bytes:
    """AAD of a value: field prefix in lower case with only a-z and 0-9 (same as Go/PHP)."""
    return (_AAD_PREFIX + re.sub(r"[^a-z0-9]", "", field.lower())).encode("utf-8")


def ini_aad(section: str, prefix: str) -> bytes:
    """AAD of an INI password: section and option prefix unchanged, NUL-separated.

    Unlike :func:`field_aad` nothing is normalized, so different sections or
    keys (``[db] password``, ``[DB] password``, ``[d] b_password``) never share
    an AAD. Section and option names cannot contain NUL (checked by the parser),
    and the own prefix keeps INI values apart from ``.env`` values.
    """
    if "\0" in section or "\0" in prefix:
        raise ValueError("NUL in INI name")
    return _INI_AAD_PREFIX + section.encode("utf-8") + b"\0" + prefix.encode("utf-8")


def _aad(field: str | bytes) -> bytes:
    return field if isinstance(field, bytes) else field_aad(field)


def encrypt(plaintext: str, field: str | bytes) -> str:
    """Encrypt for the password field ``field`` with all available sources (v3).

    ``field`` is a field name (AAD via :func:`field_aad`) or a ready AAD (bytes).
    """
    sources = _new_value_sources()
    if not sources:
        raise ConfigError(t("config.hardware_id_failed"))
    _check_strong_source(sources)
    names = sorted(sources)
    key = _key_for("v3", names, sources)
    iv = secrets.token_bytes(_IV_LENGTH)
    sealed = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), _aad(field))  # ct | tag
    return V3_PREFIX + ",".join(names) + ":" + base64.b64encode(iv + sealed).decode("ascii")


def decrypt(value: str, field: str | bytes) -> str:
    """Decrypt a v3 or v2 value of the password field ``field``.

    Raises:
        InvalidCiphertextError: for structurally invalid values.
        ConfigError: if the key is unavailable or authentication fails.
    """
    if is_v3(value):
        version = "v3"
    elif is_v2(value):
        version = "v2"
    else:
        _decode_b64(value)  # report structural errors first (as PHP)
        raise ConfigError(t("config.legacy_unsupported"))
    names, b64 = _parse_source_value(value, version)
    data = _decode_b64(b64)
    key = _key_for(version, names, _sources())
    try:
        plain = AESGCM(key).decrypt(data[:_IV_LENGTH], data[_IV_LENGTH:], _aad(field))
    except InvalidTag as exc:
        message = "decrypt: message authentication failed"
        if version == "v3":
            message += f" ({t('config.v3_key_mismatch')})"
        raise ConfigError(message) from exc
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidCiphertextError("plaintext is not valid UTF-8") from exc


def needs_upgrade(value: str) -> bool:
    """True if a value should be re-encrypted with all current sources."""
    if is_v2(value):
        return True
    try:
        names, _ = _parse_source_value(value, "v3")
        if any(_is_excluded(n) for n in names):
            return True
        sources = _new_value_sources()
    except ConfigError:
        return False
    if len(sources) <= len(names):
        return False
    return all(n in sources for n in names)


def _parse_source_value(value: str, version: str) -> tuple[list[str], str]:
    allowed = _V2_SOURCES + _V3_EXTRA_SOURCES if version == "v3" else _V2_SOURCES
    parts = value[len(version) + 1:].split(":", 1)
    if len(parts) != 2 or not parts[0]:
        raise InvalidCiphertextError(f"malformed {version} value")
    if len(parts[0]) > _MAX_NAMES_LENGTH:
        raise InvalidCiphertextError("source list too long")
    names = parts[0].split(",")
    if len(names) > _MAX_SOURCE_NAMES:
        raise InvalidCiphertextError("too many sources")
    for i, name in enumerate(names):
        if not _NAME_RE.fullmatch(name):
            raise InvalidCiphertextError("invalid source name")
        if i > 0 and names[i - 1] >= name:
            raise InvalidCiphertextError("source names not sorted or duplicated")
        if name not in allowed:
            raise InvalidCiphertextError(f"unknown {version} source {name}")
    return names, parts[1]


def _decode_b64(text: str) -> bytes:
    if not text:
        raise InvalidCiphertextError("empty encrypted password")
    if len(text) > _MAX_B64_LENGTH:
        raise InvalidCiphertextError("encrypted password too long")
    try:
        data = base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise InvalidCiphertextError("invalid base64") from exc
    if len(data) < _IV_LENGTH + _TAG_LENGTH:
        raise InvalidCiphertextError("ciphertext too short")
    return data


def _read_or_create_key_file(path: str) -> str:
    if not os.path.exists(path):
        data = secrets.token_bytes(_KEY_FILE_NEW)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        written = -1
        try:
            # restrict access before the key is written (Windows ignores 0600)
            _fileio.restrict_new_file(path)
            written = os.write(fd, data)
        finally:
            os.close(fd)
            if written != len(data):
                with contextlib.suppress(OSError):
                    os.unlink(path)
        if written != len(data):
            raise OSError("cannot write file")
        return data.hex()
    with open(path, "rb") as fh:
        data = fh.read(_KEY_FILE_MAX + 1)
    if not _KEY_FILE_MIN <= len(data) <= _KEY_FILE_MAX:
        raise OSError(f"size must be {_KEY_FILE_MIN} to {_KEY_FILE_MAX} bytes, got {len(data)}")
    return data.hex()


def _sources() -> dict[str, str]:
    """Machine-wide sources (collected once) plus fsid and key file."""
    if _state.sources_error is not None:
        raise _state.sources_error
    if _state.sources is None:
        if _state.hardware_id_override is not None:
            _state.sources = {ident.SOURCE_OVERRIDE: str(_state.hardware_id_override)}
        else:
            try:
                _state.sources = ident.collect_v3()
            except CommandTimeoutError as exc:
                _state.sources_error = ConfigError(f"{t('config.hardware_id_failed')}: {exc}")
                raise _state.sources_error from exc
    sources = dict(_state.sources)
    if _state.fsid:
        sources[ident.SOURCE_FSID] = _state.fsid
    if _state.key_file_value is not None:
        sources[ident.SOURCE_KEY_FILE] = _state.key_file_value
    return sources


def _is_excluded(name: str) -> bool:
    return (name == ident.SOURCE_HOSTNAME and _state.exclude_hostname) or (
        name == ident.SOURCE_FSID and _state.exclude_fsid
    )


def _new_value_sources() -> dict[str, str]:
    return {n: v for n, v in _sources().items() if not _is_excluded(n)}


def _check_strong_source(sources: dict[str, str]) -> None:
    if any(n in _STRONG_SOURCES for n in sources):
        return
    if not _state.allow_weak_identity:
        raise ConfigError(t("config.weak_identity"))
    if not _state.weak_warned:
        _state.weak_warned = True
        _warnings.emit(t("config.warn_weak_identity"))


def _key_for(version: str, names: list[str], sources: dict[str, str]) -> bytes:
    used: dict[str, str] = {}
    cache_key = version
    for name in names:
        if name not in sources:
            raise ConfigError(t("config.v2_source_missing", name))
        used[name] = sources[name]
        cache_key += f"\0{name}={sources[name]}"
    if cache_key not in _state.keys:
        derive = ident.derive_key_v2 if version == "v2" else ident.derive_key_v3
        _state.keys[cache_key] = derive(used)
    return _state.keys[cache_key]
