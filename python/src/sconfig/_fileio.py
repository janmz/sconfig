"""Path checks, limited reading and atomic writing of config files."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import sys
import tempfile

from . import _warnings
from ._i18n import t
from .errors import ConfigError

MAX_FILE_SIZE = 1048576
NEW_FILE_MODE = 0o600

_executable_root: str | None = None
_home_dir_for_test: str | None = None


def set_executable_root(directory: str | None) -> None:
    """Directory under which config paths may lie (default: directory of the main
    script). Paths under the current working directory or the user's home
    directory are always allowed."""
    global _executable_root
    _executable_root = directory


def set_home_dir_for_test(directory: str | None) -> None:
    global _home_dir_for_test
    _home_dir_for_test = directory


def _home_directory() -> str | None:
    if _home_dir_for_test is not None:
        return _home_dir_for_test
    home = os.environ.get("USERPROFILE" if sys.platform == "win32" else "HOME", "")
    if home:
        return home
    try:
        return os.path.expanduser("~") or None
    except (KeyError, RuntimeError):
        return None


def _executable_directory() -> str:
    if _executable_root is not None:
        return _executable_root
    main = getattr(sys.modules.get("__main__"), "__file__", None) or (sys.argv[0] if sys.argv else "")
    if main:
        return os.path.dirname(os.path.realpath(main))
    return os.getcwd()


def _is_under(path: str, base: str) -> bool:
    p = os.path.normcase(path)
    b = os.path.normcase(base).rstrip("\\/")
    return p == b or p.startswith(b + os.sep)


def resolve_path(file_path: str) -> str:
    """Absolute, symlink-resolved path that must lie under the executable
    directory, the current working directory or the user's home directory.

    Raises:
        ConfigError: if the path is invalid or escapes all bases.
    """
    if not file_path or "\0" in file_path:
        raise ConfigError(t("config.path_invalid", file_path))
    absolute = os.path.abspath(file_path)
    if os.path.exists(absolute):
        final = os.path.realpath(absolute)
    else:
        parent = os.path.dirname(absolute)
        if not os.path.isdir(parent):
            raise ConfigError(t("config.path_invalid", file_path))
        final = os.path.join(os.path.realpath(parent), os.path.basename(absolute))
    bases = [_executable_directory(), os.getcwd()]
    home = _home_directory()
    if home:
        bases.append(home)
    for base in bases:
        if os.path.isdir(base) and _is_under(final, os.path.realpath(base)):
            return final
    raise ConfigError(t("config.path_outside_executable", final))


_LINE_SPLIT = re.compile(r"\r\n|\n|\r")


def read_lines(path: str) -> list[str]:
    """All lines of a UTF-8 file without line endings (BOM removed)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_FILE_SIZE + 1)
    except OSError as exc:
        raise ConfigError(t("config.read_failed", path)) from exc
    if len(data) > MAX_FILE_SIZE:
        raise ConfigError(t("config.file_too_large", path, MAX_FILE_SIZE))
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(t("config.read_failed", f"{path}: {exc}")) from exc
    if not text:
        return []
    lines = _LINE_SPLIT.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


# Full access only for owner, SYSTEM and Administrators, no inherited entries
# (same descriptor as Go ownerOnlySDDL; chmod has no effect on Windows ACLs).
OWNER_ONLY_SDDL = "D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)"


def restrict_new_file(path: str) -> None:
    """Give a new file an owner-only ACL on Windows; no-op elsewhere (0600 applies).

    Raises:
        OSError: if the security descriptor cannot be set.
    """
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
                        ctypes.POINTER(wintypes.ULONG)]
    convert.restype = wintypes.BOOL
    set_security = advapi32.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    set_security.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    sddl_revision_1 = 1
    dacl_security_information = 0x00000004

    descriptor = wintypes.LPVOID()
    if not convert(OWNER_ONLY_SDDL, sddl_revision_1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not set_security(path, dacl_security_information, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.LocalFree(descriptor)


def _replace_windows(tmp: str, target: str) -> bool:
    """ReplaceFileW keeps owner, ACL and attributes of the existing target."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.ReplaceFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    replacefile_ignore_merge_errors = 0x2
    return bool(kernel32.ReplaceFileW(target, tmp, None, replacefile_ignore_merge_errors, None, None))


def write_atomic(path: str, content: str) -> None:
    """Write UTF-8 content via a temporary file in the same directory.

    Existing permissions are kept (Windows: owner/ACL via ReplaceFileW), new
    files get 0600 (Windows: owner-only ACL). Warns if an existing file is
    readable by other users, and if ReplaceFileW fails and the file had to be
    renamed (it then gets the owner-only ACL, as a new file).

    Raises:
        ConfigError: if the file cannot be written.
    """
    directory = os.path.dirname(path) or "."
    exists = os.path.exists(path)
    mode = stat.S_IMODE(os.stat(path).st_mode) if exists else NEW_FILE_MODE
    try:
        fd, tmp = tempfile.mkstemp(prefix=".sconfig", dir=directory)
    except OSError as exc:
        raise ConfigError(t("config.failed_writing", path, "cannot create temporary file")) from exc
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        if exists and sys.platform != "win32":
            st = os.stat(path)
            with contextlib.suppress(OSError):  # needs privileges; else current user
                os.chown(tmp, st.st_uid, st.st_gid)
            if mode & 0o077:
                _warnings.emit(t("config.warn_permissions", path, f"{mode:04o}"))
        if not exists:
            restrict_new_file(tmp)
            os.replace(tmp, path)
        elif sys.platform != "win32":
            os.replace(tmp, path)
        elif not _replace_windows(tmp, path):
            # a plain rename would drop the ACL of the existing file
            restrict_new_file(tmp)
            _warnings.emit(t("config.warn_replace_fallback", path))
            os.replace(tmp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise ConfigError(t("config.failed_writing", path, exc)) from exc
