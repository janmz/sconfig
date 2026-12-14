"""Known-answer tests shared with Go and PHP, HKDF, identity and crypto rules."""

from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

import pytest

import sconfig
from sconfig import _command, _crypto, _identity
from sconfig.errors import ConfigError, InvalidCiphertextError

from .conftest import REPO_ROOT


def test_v3_keys(vectors: dict) -> None:
    for case in vectors["v3_keys"]:
        assert _identity.derive_key_v3(case["sources"]).hex() == case["key"]
    # v2 and v3 differ for the same sources
    assert _identity.derive_key_v2({"override": "12345"}).hex() != vectors["v3_keys"][1]["key"]


def test_shared_values_decrypt(vectors: dict) -> None:
    for case in vectors["values"]:
        _crypto.set_hardware_id_override(int(case["override"]))
        assert _crypto.decrypt(case["value"], case["field"]) == case["plaintext"]
        # the field name is compared in lower case with a-z0-9 only (Go/PHP spelling)
        assert _crypto.decrypt(case["value"], case["field"].upper()) == case["plaintext"]
        with pytest.raises(ConfigError):
            _crypto.decrypt(case["value"], "other")


def test_ini_values_decrypt(vectors: dict) -> None:
    """Fixed INI vectors: the INI AAD must never change (existing files)."""
    assert vectors["ini_values"]
    for case in vectors["ini_values"]:
        _crypto.set_hardware_id_override(int(case["override"]))
        aad = _crypto.ini_aad(case["section"], case["prefix"])
        assert _crypto.decrypt(case["value"], aad) == case["plaintext"]
        with pytest.raises(ConfigError):  # not usable as .env field
            _crypto.decrypt(case["value"], case["section"] + case["prefix"])
        with pytest.raises(ConfigError):  # case of the section matters
            _crypto.decrypt(case["value"], _crypto.ini_aad(case["section"].upper(), case["prefix"]))


@pytest.mark.parametrize("name", ["hostname", "machtype", "fsid"])
def test_normalization(vectors: dict, name: str) -> None:
    func = {
        "hostname": _identity.normalize_hostname,
        "machtype": _identity.normalize_mach_type,
        "fsid": _identity.normalize_fsid,
    }[name]
    for raw, want in vectors[f"normalize_{name}"]:
        assert func(raw) == want, raw
    assert _identity.normalize_hostname("a" * 256) == ""


def test_hkdf_rfc5869_case1() -> None:
    okm = _identity._hkdf_sha256(bytes([0x0B] * 22), bytes(range(13)), bytes(range(0xF0, 0xFA)), 42)
    assert okm.hex() == (
        "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865"
    )


def test_uuid_and_machine_id() -> None:
    assert _identity.normalize_uuid("{1B4E28BA-2FA1-11D2-883F-0016D3CCA427}\r\n") == (
        "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
    )
    assert _identity.normalize_uuid("03000200-0400-0500-0006-000700080009") == ""
    assert _identity.normalize_uuid("kein-uuid") == ""
    assert _identity.normalize_machine_id("0" * 32) == ""
    assert _identity.normalize_machine_id("ABCDEF0123456789abcdef0123456789\n") == (
        "abcdef0123456789abcdef0123456789"
    )


def test_encrypt_roundtrip_and_format() -> None:
    value = _crypto.encrypt("päss wörd", "Database")
    assert value.startswith("v3:override:")
    assert _crypto.decrypt(value, "DATABASE") == "päss wörd"
    assert not _crypto.needs_upgrade(value)
    assert _crypto.needs_upgrade("v2:override:AAAA")


@pytest.mark.parametrize(
    "value",
    [
        "v3::AAAA",
        "v3:override",
        "v3:zzz:" + "A" * 40,
        "v3:override,machtype:" + "A" * 40,  # not sorted
        "v3:override:!!!",
        "v3:override:QUJD",  # too short
        "v2:hostname:QUJD",  # hostname is no v2 source
    ],
)
def test_invalid_values(value: str) -> None:
    with pytest.raises(InvalidCiphertextError):
        _crypto.decrypt(value, "x")


def test_legacy_value_is_reported() -> None:
    with pytest.raises(ConfigError, match="legacy"):
        _crypto.decrypt("A" * 40, "x")


def test_collect_v3_real_machine(isolated: Path) -> None:
    if sys.platform == "win32":
        # A fresh CI runner needs more than the 30 s limit for the first PowerShell/CIM
        # start; warm it up with a longer limit so that the real call below is timed
        # under normal conditions (the limit itself stays tested).
        _command.run(
            [_command.windows_system_dir() + "\\WindowsPowerShell\\v1.0\\powershell.exe",
             "-NoProfile", "-NonInteractive", "-Command",
             "(Get-CimInstance -ClassName Win32_ComputerSystemProduct).UUID"],
            timeout=300.0,
        )
    sources = _identity.collect_v3()
    for name, value in sources.items():
        assert re.fullmatch(r"[a-z0-9]{1,32}", name)
        assert value
    assert "machtype" in sources
    assert _identity.file_system_id(str(isolated / "missing" / "x.ini")) != ""


def test_debug_sources_masks_values() -> None:
    masked = sconfig.debug_sources()
    assert "machtype" in masked
    assert all("…" in v for v in masked.values())


def _real_identity(host: dict, fsids: dict) -> None:
    _crypto.set_hardware_id_override(None)
    _identity.v2_sources_func = lambda: {"machineid": "0123456789abcdef0123456789abcdef"}
    _identity.hostname_func = lambda: host["name"]
    _identity.file_system_id_func = lambda path: fsids.get(path[:1], "abc1")


def test_binds_hostname_and_file_system(isolated: Path) -> None:
    host = {"name": "host-a"}
    fsids: dict[str, str] = {}
    _real_identity(host, fsids)
    _crypto.set_file(str(isolated / "a.ini"))
    value = _crypto.encrypt("geheim", "db")
    assert value.startswith("v3:fsid,hostname,machineid,machtype:")
    host["name"] = "host-b"
    _crypto.reset()
    _crypto.set_file(str(isolated / "a.ini"))
    with pytest.raises(ConfigError, match="renamed"):
        _crypto.decrypt(value, "db")
    # without hostname binding new values survive a rename
    sconfig.set_use_hostname(False)
    assert _crypto.needs_upgrade(value)
    value2 = _crypto.encrypt("geheim", "db")
    assert "hostname" not in value2.split(":")[1]


def test_weak_identity(warnings_list: list[str], isolated: Path) -> None:
    _crypto.set_hardware_id_override(None)
    _identity.v2_sources_func = dict
    _identity.hostname_func = lambda: "host-a"
    _crypto.set_file(str(isolated / "a.ini"))
    with pytest.raises(ConfigError, match="strong"):
        _crypto.encrypt("x", "db")
    sconfig.set_allow_weak_identity(True)
    _crypto.encrypt("x", "db")
    _crypto.encrypt("y", "db")
    assert len(warnings_list) == 1


def test_key_file(isolated: Path) -> None:
    key_path = isolated / "secret.key"
    sconfig.set_key_file(str(key_path))
    assert key_path.stat().st_size == 32
    if sys.platform != "win32":
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    value = _crypto.encrypt("x", "db")
    assert value.startswith("v3:keyfile,override:")
    sconfig.set_key_file(None)
    with pytest.raises(ConfigError):
        _crypto.decrypt(value, "db")
    small = isolated / "small.key"
    small.write_bytes(b"short")
    with pytest.raises(ConfigError):
        sconfig.set_key_file(str(small))


def test_locales_in_sync() -> None:
    package = Path(sconfig.__file__).parent / "locales"
    for lang in ("en", "de"):
        shared = (REPO_ROOT / "locales" / f"{lang}.json").read_bytes()
        assert (package / f"{lang}.json").read_bytes() == shared


def test_version_matches_go() -> None:
    go_version = (REPO_ROOT / "version.go").read_text(encoding="utf-8")
    m = re.search(r'Version = "(\d+\.\d+\.\d+)\.\d+"', go_version)
    assert m and m.group(1) == sconfig.__version__


def test_no_console_flag_on_windows() -> None:
    if os.name == "nt":
        from sconfig import _command

        assert _command.windows_system_dir().lower().endswith("system32")
