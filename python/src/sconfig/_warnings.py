"""Warning channel of the library (migrated values, readable files, ...)."""

from __future__ import annotations

import logging
from collections.abc import Callable

_log = logging.getLogger("sconfig")
_handler: Callable[[str], None] | None = None


def set_warning_handler(handler: Callable[[str], None] | None) -> None:
    """Set the function that receives warning texts; None restores the default
    (logging, logger "sconfig")."""
    global _handler
    _handler = handler


def emit(message: str) -> None:
    if _handler is not None:
        _handler(message)
    else:
        _log.warning("sconfig: %s", message)
