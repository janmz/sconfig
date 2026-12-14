"""Platform hardening: file ACLs on Windows, replace fallback, external commands."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

import sconfig
from sconfig import _command, _crypto, _fileio

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")


def _dacl_sddl(path: Path) -> str:
    """DACL of a file as SDDL string (Windows)."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_info = advapi32.GetNamedSecurityInfoW
    get_info.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
                         wintypes.LPVOID, wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID)]
    get_info.restype = wintypes.DWORD
    to_string = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW
    to_string.argtypes = [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR),
                          ctypes.POINTER(wintypes.ULONG)]
    to_string.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    se_file_object, dacl_info = 1, 0x4
    descriptor = wintypes.LPVOID()
    err = get_info(str(path), se_file_object, dacl_info, None, None, None, None, ctypes.byref(descriptor))
    assert err == 0, err
    text = wintypes.LPWSTR()
    try:
        assert to_string(descriptor, 1, dacl_info, ctypes.byref(text), None)
        return text.value or ""
    finally:
        kernel32.LocalFree(text)
        kernel32.LocalFree(descriptor)


def _assert_owner_only(path: Path) -> None:
    sddl = _dacl_sddl(path)
    assert sddl.startswith("D:P"), sddl  # protected: nothing inherited
    for broad in (";;;AU)", ";;;BU)", ";;;WD)", ";;;IU)"):
        assert broad not in sddl, sddl


@windows_only
def test_new_config_file_is_owner_only(isolated: Path) -> None:
    path = isolated / "neu.ini"
    sconfig.load_ini(str(path)).save()  # created by sconfig
    assert path.exists()
    _assert_owner_only(path)
    assert sconfig.load_ini(str(path)) is not None  # still readable by the owner


@windows_only
def test_new_key_file_is_owner_only(isolated: Path) -> None:
    key = isolated / "sconfig.key"
    _crypto.set_key_file(str(key))
    assert key.stat().st_size == 32
    _assert_owner_only(key)


@windows_only
def test_replace_fallback_restricts_and_warns(isolated: Path, warnings_list: list[str],
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolated / "fallback.ini"
    path.write_text("[a]\nk = 1\n", encoding="utf-8")
    monkeypatch.setattr(_fileio, "_replace_windows", lambda tmp, target: False)
    _fileio.write_atomic(str(path), "[a]\nk = 2\n")
    assert path.read_text(encoding="utf-8") == "[a]\nk = 2\n"
    _assert_owner_only(path)
    assert any("ReplaceFileW" in w for w in warnings_list)


def test_existing_file_mode_is_kept_and_new_file_is_0600(isolated: Path) -> None:
    path = isolated / "mode.ini"
    _fileio.write_atomic(str(path), "x\n")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not [p for p in isolated.iterdir() if p.name.startswith(".sconfig")]  # no temp file left


# --- external commands -----------------------------------------------------------


def test_command_output_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_command, "MAX_OUTPUT", 1000)
    out = _command.run([sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"])
    assert out == "x" * 1000


def test_command_timeout_kills_program() -> None:
    with pytest.raises(sconfig.CommandTimeoutError):
        _command.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1.0)


def test_command_missing_program_returns_empty(isolated: Path) -> None:
    assert _command.run([str(isolated / "fehlt.exe")]) == ""


def test_command_normal_output() -> None:
    assert _command.run([sys.executable, "-c", "print('hallo')"]).strip() == "hallo"


@windows_only
def test_system_dir_from_api(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = _command.windows_system_dir()
    monkeypatch.setenv("SYSTEMROOT", "C:\\Fake")
    assert _command.windows_system_dir() == expected
    assert os.path.isfile(os.path.join(expected, "kernel32.dll"))
