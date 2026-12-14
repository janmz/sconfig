"""Running external commands for the machine identity (same rules as PHP Command).

Commands run without a shell, with an absolute program path, a minimal
environment, a timeout and limited output; on Windows without a console window.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import threading
import time

from .errors import CommandTimeoutError

DEFAULT_TIMEOUT = 15.0
POWERSHELL_TIMEOUT = 30.0
MAX_OUTPUT = 1048576
KILL_WAIT = 2.0

_WINDOWS_ENV = (
    "SystemRoot", "windir", "SystemDrive", "ComSpec", "PATHEXT", "TEMP", "TMP",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "ProgramData", "ProgramFiles",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "OS", "COMPUTERNAME", "USERNAME",
)
_CREATE_NO_WINDOW = 0x08000000
_SAFE_ROOT = re.compile(r'^[A-Za-z]:\\[^;%"<>|?*]*$')


def _system_directory_api() -> str:
    """System32 directory from GetSystemDirectoryW ('' if unavailable)."""
    if sys.platform != "win32":
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(260)
    try:
        n = ctypes.WinDLL("kernel32").GetSystemDirectoryW(buf, len(buf))
    except (OSError, AttributeError):
        return ""
    return buf.value if 0 < n < len(buf) else ""


def windows_system_dir() -> str:
    """System32 directory from the Windows API (same as Go); the environment
    variable SystemRoot only as fallback and only if it is a plain existing path."""
    api = _system_directory_api()
    if api:
        return api
    root = os.environ.get("SYSTEMROOT", "")  # os.environ is case-insensitive on Windows
    if _SAFE_ROOT.match(root) and os.path.isfile(os.path.join(root, "System32", "kernel32.dll")):
        return root.rstrip("\\") + "\\System32"
    return "C:\\Windows\\System32"


def _environment() -> dict[str, str]:
    if sys.platform != "win32":
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}
        for name in ("LANG", "LC_ALL", "LC_MESSAGES", "LC_CTYPE"):
            value = os.environ.get(name)
            if value:
                env[name] = value
        return env
    sysdir = windows_system_dir()
    env = {
        "PATH": f"{sysdir};{sysdir}\\Wbem;{sysdir}\\WindowsPowerShell\\v1.0",
        "NoDefaultCurrentDirectoryInExePath": "1",
    }
    for name in _WINDOWS_ENV:
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def run(args: list[str], timeout: float = DEFAULT_TIMEOUT) -> str:
    """Run a program (absolute path) and return its standard output.

    Returns '' if the program cannot be started. At most ``MAX_OUTPUT`` bytes
    are read; a program producing more is stopped. After a timeout the program
    is killed and waited for at most ``KILL_WAIT`` seconds (like Go WaitDelay).

    Raises:
        CommandTimeoutError: if the program does not finish within ``timeout`` seconds.
    """
    kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed absolute program paths only
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(),
            **kwargs,  # type: ignore[arg-type]
        )
    except OSError:
        return ""
    result: list[bytes] = []

    def read_limited() -> None:
        assert proc.stdout is not None
        with contextlib.suppress(OSError, ValueError):
            result.append(proc.stdout.read(MAX_OUTPUT + 1))

    reader = threading.Thread(target=read_limited, name="sconfig-command", daemon=True)
    deadline = time.monotonic() + timeout
    reader.start()
    reader.join(timeout)
    try:
        if reader.is_alive():
            raise CommandTimeoutError(f"external command timed out: {args[0]} ({timeout:.0f} s)")
        data = result[0] if result else b""
        if len(data) > MAX_OUTPUT:
            data = data[:MAX_OUTPUT]
            proc.kill()
        try:
            proc.wait(max(deadline - time.monotonic(), 0.0))
        except subprocess.TimeoutExpired as exc:
            raise CommandTimeoutError(f"external command timed out: {args[0]} ({timeout:.0f} s)") from exc
    finally:
        if proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(KILL_WAIT)
        reader.join(KILL_WAIT)
        # close only after the reader ended: close() would wait for the lock
        # of a blocked read (e.g. a grandchild still holds the pipe open)
        if proc.stdout is not None and not reader.is_alive():
            with contextlib.suppress(OSError):
                proc.stdout.close()
    return data.decode("utf-8", "replace")
