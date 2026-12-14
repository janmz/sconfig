"""Machine identity "v3" (new values) and "v2" (read and migrate).

Same specification as Go (hwid_v2.go, hwid_v3.go) and PHP (MachineIdentity.php),
verified by the shared test vectors in ``testdata/vectors.json``:

* v2 sources: Windows machineguid (registry, 64-bit view) and smbiosuuid
  (PowerShell CIM), Linux machineid (/etc/machine-id), macOS ioplatformuuid
  (ioreg), FreeBSD hostuuid (sysctl kern.hostuuid).
* v3 sources: all v2 sources plus hostname, machtype (native architecture,
  normalized) and fsid (file system of the config file: Windows volume serial
  number, Linux ``stat -f -c %i``, otherwise st_dev).
* Key: HKDF-SHA256 over "<name>=<value>\\n" of the used sources sorted by name,
  32 bytes; v2: salt "sconfig-v2", info "sconfig v2 aes-256-gcm"; v3: salt
  "sconfig-v3", info "sconfig v3 aes-256-gcm".
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import socket
import sys
from collections.abc import Callable

from . import _command

KDF_SALT_V2 = b"sconfig-v2"
KDF_INFO_V2 = b"sconfig v2 aes-256-gcm"
KDF_SALT_V3 = b"sconfig-v3"
KDF_INFO_V3 = b"sconfig v3 aes-256-gcm"

SOURCE_MACHINE_GUID = "machineguid"
SOURCE_SMBIOS_UUID = "smbiosuuid"
SOURCE_MACHINE_ID = "machineid"
SOURCE_IOPLATFORM_UUID = "ioplatformuuid"
SOURCE_HOST_UUID = "hostuuid"
SOURCE_OVERRIDE = "override"
SOURCE_KEY_FILE = "keyfile"
SOURCE_HOSTNAME = "hostname"
SOURCE_MACHTYPE = "machtype"
SOURCE_FSID = "fsid"

_PLACEHOLDER_HOSTNAMES = ("localhost", "localhost.localdomain")
_PLACEHOLDER_UUIDS = (
    "00000000-0000-0000-0000-000000000000",
    "ffffffff-ffff-ffff-ffff-ffffffffffff",
    "03000200-0400-0500-0006-000700080009",
    "00020003-0004-0005-0006-000700080009",
)
# Characters removed by PHP trim() (Go: strings.TrimSpace on ASCII input)
_TRIM = " \t\n\r\0\x0b"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MAX_MACHINE_ID_FILE = 4096

# Test hooks (None = real functions)
hostname_func: Callable[[], str] | None = None
file_system_id_func: Callable[[str], str] | None = None
v2_sources_func: Callable[[], dict[str, str]] | None = None


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER)


def normalize_hostname(value: str) -> str:
    """Trim and lower-case; '' for empty, too long, non-printable or placeholder names."""
    v = _ascii_lower(value.strip(_TRIM))
    if (
        not v
        or len(v.encode("utf-8")) > 255
        or v in _PLACEHOLDER_HOSTNAMES
        or not re.fullmatch(r"[\x21-\x7e]+", v)
    ):
        return ""
    return v


def normalize_mach_type(value: str) -> str:
    """Map architecture names to one canonical name ('' if invalid/unknown)."""
    v = _ascii_lower(value.strip(_TRIM))
    if v in ("x86_64", "amd64", "x64", "em64t"):
        return "amd64"
    if v in ("aarch64", "arm64", "aarch64_be"):
        return "arm64"
    if v in ("i386", "i486", "i586", "i686", "x86", "i86pc"):
        return "386"
    if v == "unknown":
        return ""
    if v == "arm" or v.startswith("armv"):
        return "arm"
    return v if re.fullmatch(r"[a-z0-9_]{1,32}", v) else ""


def normalize_fsid(value: str) -> str:
    """Validate a hex file system ID and remove leading zeros ('' for 0)."""
    v = _ascii_lower(value.strip(_TRIM))
    if not re.fullmatch(r"[0-9a-f]{1,16}", v):
        return ""
    return v.lstrip("0")


def normalize_uuid(value: str) -> str:
    """Trim, lower-case and remove braces; '' for malformed or placeholder UUIDs."""
    v = _ascii_lower(value.strip(_TRIM))
    if v.startswith("{"):
        v = v[1:]
    if v.endswith("}"):
        v = v[:-1]
    if not _UUID_RE.fullmatch(v) or v in _PLACEHOLDER_UUIDS:
        return ""
    return v


def normalize_machine_id(value: str) -> str:
    """Validate a systemd/dbus machine ID (32 hex digits, not all zero)."""
    v = _ascii_lower(value.strip(_TRIM))
    if not re.fullmatch(r"[0-9a-f]{32}", v) or not v.strip("0"):
        return ""
    return v


def parse_ioreg_platform_uuid(out: str) -> str:
    m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
    return m.group(1) if m else ""


def _read_registry_sz(path: str, name: str) -> str:
    """REG_SZ value from HKEY_LOCAL_MACHINE (64-bit view), '' if unavailable."""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as key:
            value, kind = winreg.QueryValueEx(key, name)
    except OSError:
        return ""
    return value if kind == winreg.REG_SZ and isinstance(value, str) else ""


def collect_v2() -> dict[str, str]:
    """All v2 sources of this system; unreadable sources are left out.

    Raises:
        CommandTimeoutError: if an external command hangs.
    """
    if v2_sources_func is not None:
        return dict(v2_sources_func())
    sources: dict[str, str] = {}
    if sys.platform == "win32":
        value = normalize_uuid(_read_registry_sz(r"SOFTWARE\Microsoft\Cryptography", "MachineGuid"))
        if value:
            sources[SOURCE_MACHINE_GUID] = value
        out = _command.run(
            [
                _command.windows_system_dir() + "\\WindowsPowerShell\\v1.0\\powershell.exe",
                "-NoProfile", "-NonInteractive", "-Command",
                "(Get-CimInstance -ClassName Win32_ComputerSystemProduct).UUID",
            ],
            _command.POWERSHELL_TIMEOUT,
        )
        value = normalize_uuid(out)
        if value:
            sources[SOURCE_SMBIOS_UUID] = value
    elif sys.platform.startswith("linux"):
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                with open(path, "rb") as fh:
                    data = fh.read(_MAX_MACHINE_ID_FILE).decode("ascii", "replace")
            except OSError:
                continue
            value = normalize_machine_id(data)
            if value:
                sources[SOURCE_MACHINE_ID] = value
                break
    elif sys.platform == "darwin":
        out = _command.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
        value = normalize_uuid(parse_ioreg_platform_uuid(out))
        if value:
            sources[SOURCE_IOPLATFORM_UUID] = value
    elif "bsd" in sys.platform:
        value = normalize_uuid(_command.run(["/sbin/sysctl", "-n", "kern.hostuuid"]))
        if value:
            sources[SOURCE_HOST_UUID] = value
    return sources


def _read_mach_type() -> str:
    if sys.platform == "win32":
        return normalize_mach_type(
            _read_registry_sz(
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", "PROCESSOR_ARCHITECTURE"
            )
        )
    # hw.optional.arm64 is 1 on Apple silicon, also under Rosetta
    if sys.platform == "darwin":
        if _command.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"]).strip() == "1":
            return "arm64"
    return normalize_mach_type(os.uname().machine)


def collect_v3() -> dict[str, str]:
    """Machine-wide v3 sources (v2 sources plus hostname and machtype); fsid is
    added per config file by the crypto layer."""
    sources = collect_v2()
    try:
        raw = hostname_func() if hostname_func is not None else socket.gethostname()
    except OSError:
        raw = ""
    value = normalize_hostname(raw)
    if value:
        sources[SOURCE_HOSTNAME] = value
    value = _read_mach_type()
    if value:
        sources[SOURCE_MACHTYPE] = value
    return sources


def _existing_path_for(path: str) -> str:
    current = path
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _windows_volume_serial(path: str) -> int | None:
    """Volume serial number via GetFileInformationByHandle (as Go)."""
    import ctypes
    from ctypes import wintypes

    class _FileTime(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class _Info(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created", _FileTime),
            ("accessed", _FileTime),
            ("written", _FileTime),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Info)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    file_read_attributes = 0x80
    share_all = 0x1 | 0x2 | 0x4
    open_existing = 3
    backup_semantics = 0x02000000
    invalid = wintypes.HANDLE(-1).value
    handle = kernel32.CreateFileW(path, file_read_attributes, share_all, None, open_existing,
                                  backup_semantics, None)
    if handle in (None, invalid):
        return None
    try:
        info = _Info()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return None
        return int(info.volume_serial)
    finally:
        kernel32.CloseHandle(handle)


def file_system_id(path: str) -> str:
    """Normalized ID of the file system holding ``path`` (or its nearest existing
    parent), '' if it cannot be read.

    Raises:
        CommandTimeoutError: if an external command hangs.
    """
    path = _existing_path_for(path)
    if file_system_id_func is not None:
        return file_system_id_func(path)
    if sys.platform == "win32":
        serial = _windows_volume_serial(path)
        return "" if serial is None else normalize_fsid(f"{serial:x}")
    if sys.platform.startswith("linux"):
        # statfs f_fsid; GNU coreutils and busybox print val[0]<<32 | val[1]
        for tool in ("/usr/bin/stat", "/bin/stat"):
            if os.path.isfile(tool):
                return normalize_fsid(_command.run([tool, "-f", "-c", "%i", "--", path]))
        return ""
    try:
        dev = os.stat(path).st_dev
    except OSError:
        return ""
    if sys.platform == "darwin":
        dev &= 0xFFFFFFFF  # dev_t is 32 bit
    return normalize_fsid(f"{dev:x}") if dev >= 0 else ""


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-SHA256 (RFC 5869), identical to PHP hash_hkdf() and Go x/crypto/hkdf."""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def _derive(sources: dict[str, str], salt: bytes, info: bytes) -> bytes:
    if not sources:
        raise ValueError("no machine identity source available")
    ikm = "".join(f"{name}={sources[name]}\n" for name in sorted(sources)).encode("utf-8")
    return _hkdf_sha256(ikm, salt, info)


def derive_key_v2(sources: dict[str, str]) -> bytes:
    """AES-256 key of the v2 format for the given sources."""
    return _derive(sources, KDF_SALT_V2, KDF_INFO_V2)


def derive_key_v3(sources: dict[str, str]) -> bytes:
    """AES-256 key of the v3 format for the given sources."""
    return _derive(sources, KDF_SALT_V3, KDF_INFO_V3)
