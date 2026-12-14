"""sconfig – config files with transparent, machine-bound password encryption.

Python variant of https://github.com/janmz/sconfig (Go: JSON, PHP: .env).
Encrypted values use the shared v3 format (AES-256-GCM, key derived from the
machine identity, the host name and the file system of the config file), so
.env files are interchangeable with the PHP variant.

Example::

    import sconfig

    cfg = sconfig.load_ini("config.ini")      # encrypts plaintext passwords in the file
    password = cfg.get("strava", "password")  # decrypted in memory
"""

from __future__ import annotations

from . import _crypto, _fileio, _identity
from ._i18n import set_language
from ._warnings import set_warning_handler
from .config import EnvConfig, IniConfig, _api_lock, load_env, load_ini, password_marker
from .errors import CommandTimeoutError, ConfigError, InvalidCiphertextError

__version__ = "3.2.1"

__all__ = [
    "CommandTimeoutError",
    "ConfigError",
    "EnvConfig",
    "IniConfig",
    "InvalidCiphertextError",
    "debug_sources",
    "load_env",
    "load_ini",
    "password_marker",
    "set_allow_weak_identity",
    "set_executable_root",
    "set_key_file",
    "set_language",
    "set_use_file_system_id",
    "set_use_hostname",
    "set_warning_handler",
]


def set_key_file(path: str | None) -> None:
    """Use a secret key file as additional identity source "keyfile".

    A missing file is created with 32 random bytes (0600). Values encrypted with
    a key file can only be decrypted with the same file. Call before loading;
    None removes it. The path must lie under the script directory, the current
    working directory or the home directory.

    Raises:
        ConfigError: if the file cannot be read or created.
    """
    with _api_lock:
        _crypto.set_key_file(None if path is None else _fileio.resolve_path(path))


def set_allow_weak_identity(allow: bool) -> None:
    """Allow new values without a strong identity source (warns once)."""
    _crypto.set_allow_weak_identity(allow)


def set_use_hostname(use: bool) -> None:
    """Bind new values to the host name (default True)."""
    _crypto.set_use_hostname(use)


def set_use_file_system_id(use: bool) -> None:
    """Bind new values to the file system of the config file (default True)."""
    _crypto.set_use_file_system_id(use)


def set_executable_root(directory: str | None) -> None:
    """Directory under which config paths may lie besides the current working
    directory and the home directory (default: directory of the main script)."""
    _fileio.set_executable_root(directory)


def debug_sources(config_path: str | None = None) -> dict[str, str]:
    """Names of the identity sources available on this machine with masked
    values (for diagnostics; no secrets are returned)."""
    with _api_lock:
        sources = _identity.collect_v3()
        if config_path is not None:
            fsid = _identity.file_system_id(_fileio.resolve_path(config_path))
            if fsid:
                sources[_identity.SOURCE_FSID] = fsid
    return {name: _mask(value) for name, value in sorted(sources.items())}


def _mask(value: str) -> str:
    return value[:2] + "…" + value[-2:] if len(value) > 6 else "…"

