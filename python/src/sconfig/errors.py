"""Exceptions of the sconfig package."""

from __future__ import annotations


class ConfigError(RuntimeError):
    """Configuration cannot be read, decrypted or written."""


class InvalidCiphertextError(ConfigError):
    """An encrypted value is structurally invalid (format, base64, length)."""


class CommandTimeoutError(ConfigError):
    """An external command used to read the machine identity did not finish in time."""
