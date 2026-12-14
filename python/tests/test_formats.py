"""Tests for loading/saving .env and INI files with passwords."""

from __future__ import annotations

import configparser
import os
from pathlib import Path

import pytest

import sconfig
from sconfig import _crypto, envfile, inifile
from sconfig.errors import ConfigError

MARKER = "Enter new password here"


# --- .env (PHP format) ---------------------------------------------------------


def test_env_encrypts_and_preserves_format(isolated: Path) -> None:
    path = isolated / ".env"
    path.write_text(
        "# Kommentar\nexport APP_NAME='Mein Programm'\nDB_PASSWORD=geheim # kein Kommentar\n"
        "DB_USER=\"jan\"\n\nIRGENDWAS\n",
        encoding="utf-8",
    )
    cfg = sconfig.load_env(str(path))
    assert cfg.get("DB_PASSWORD") == "geheim # kein Kommentar"
    assert cfg.get("APP_NAME") == "Mein Programm"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Kommentar\nexport APP_NAME='Mein Programm'\n")
    assert f'DB_PASSWORD="{MARKER}"' in text
    assert "DB_SECURE_PASSWORD=v3:override:" in text
    assert "\n\nIRGENDWAS\n" in text
    assert "geheim" not in text
    # second load does not change the file
    before = path.read_bytes()
    assert sconfig.load_env(str(path)).get("DB_PASSWORD") == "geheim # kein Kommentar"
    assert path.read_bytes() == before


def test_env_v2_is_migrated_silently(isolated: Path, vectors: dict, warnings_list: list[str]) -> None:
    v2 = vectors["values"][1]
    path = isolated / "v2.env"
    path.write_text(
        f'DATABASE_PASSWORD="{MARKER}"\nDATABASE_SECURE_PASSWORD={v2["value"]}\n', encoding="utf-8"
    )
    # owner-only as recommended; otherwise (umask 022 on Linux/macOS) the
    # correct permission warning would be the only warning here
    os.chmod(path, 0o600)
    cfg = sconfig.load_env(str(path))
    assert cfg.get("DATABASE_PASSWORD") == "v2-secret"
    assert "DATABASE_SECURE_PASSWORD=v3:override:" in path.read_text(encoding="utf-8")
    assert warnings_list == []


def test_env_reads_go_php_value(isolated: Path, vectors: dict) -> None:
    v3 = vectors["values"][0]
    path = isolated / "shared.env"
    path.write_text(f"SHARED_PASSWORD={MARKER.replace(' ', ' ')}\nSHARED_SECURE_PASSWORD={v3['value']}\n",
                    encoding="utf-8")
    assert sconfig.load_env(str(path)).get("SHARED_PASSWORD") == "shared-secret"


def test_env_marker_without_secure_value(isolated: Path) -> None:
    path = isolated / "x.env"
    path.write_text(f'A_PASSWORD="{MARKER}"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="secure password field is empty"):
        sconfig.load_env(str(path))


def test_env_set_save_and_export(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("THEME", raising=False)
    monkeypatch.delenv("API_PASSWORD", raising=False)
    path = isolated / "app.env"
    path.write_text("THEME=dark\nAPI_PASSWORD=abc\n", encoding="utf-8")
    cfg = sconfig.load_env(str(path), export=True)
    assert os.environ["THEME"] == "dark"
    assert "API_PASSWORD" not in os.environ  # passwords only with export_passwords
    cfg.set("THEME", "light")
    cfg.set("NEW_KEY", "a b")
    cfg.save()
    text = path.read_text(encoding="utf-8")
    assert "THEME=light" in text and 'NEW_KEY="a b"' in text and f'API_PASSWORD="{MARKER}"' in text
    with pytest.raises(ValueError):
        cfg.set("EVIL", "x\nINJECTED=1")
    with pytest.raises(ValueError):
        cfg.set("1BAD", "x")
    # clean copy with plaintext
    cfg.save(str(isolated / "plain.env"), clean=True)
    assert "API_PASSWORD=abc" in (isolated / "plain.env").read_text(encoding="utf-8")


def test_env_parse_rules() -> None:
    parsed, entries = envfile.parse(["A = \"x y\" ", "B='q\"q'", "C=", "export D=1", "  # c", "kaputt"])
    assert parsed == {"A": "x y", "B": 'q"q', "C": "", "D": "1"}
    assert envfile.render(entries, parsed).splitlines() == ['A="x y"', "B='q\"q'", "C=", "export D=1",
                                                             "  # c", "kaputt"]
    assert envfile.format_value('say "hi"', "") == "'say \"hi\"'"


# --- INI -----------------------------------------------------------------------

INI = """; Konfiguration
[strava]
email = jan@example.com
password = s3cr%t ; mit Semikolon

[email]
smtp_server: smtp.example.com
smtp_port = 587
sender_password=mail-pw
recipient_email = a@example.com
  # eingerückter Kommentar
notes = erste Zeile
    zweite Zeile
"""


def test_ini_dialect_matches_configparser() -> None:
    lines = INI.splitlines()
    doc = inifile.parse(lines)
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(INI)
    for section in cp.sections():
        assert dict(cp[section]) == doc.values[section]


def test_ini_encrypts_passwords(isolated: Path) -> None:
    path = isolated / "config.ini"
    path.write_text(INI, encoding="utf-8")
    cfg = sconfig.load_ini(str(path))
    assert cfg.get("strava", "password") == "s3cr%t ; mit Semikolon"
    assert cfg.get("email", "sender_password") == "mail-pw"
    assert cfg.get("email", "SMTP_PORT") == "587"
    assert cfg.get_int("email", "smtp_port") == 587
    assert cfg.get("email", "notes") == "erste Zeile\nzweite Zeile"
    text = path.read_text(encoding="utf-8")
    assert "s3cr%t" not in text and "mail-pw" not in text
    assert f"password = {MARKER}\nsecure_password = v3:override:" in text
    assert f"sender_password={MARKER}\nsender_secure_password = v3:override:" not in text  # appended at end
    assert "sender_secure_password = v3:override:" in text
    assert "smtp_server: smtp.example.com" in text
    assert "  # eingerückter Kommentar\nnotes = erste Zeile\n    zweite Zeile" in text
    # values are bound to section and key
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(text)
    secure = cp["strava"]["secure_password"]
    assert _crypto.decrypt(secure, _crypto.ini_aad("strava", "")) == "s3cr%t ; mit Semikolon"
    for other in (_crypto.ini_aad("email", "sender"), _crypto.ini_aad("Strava", ""),
                  _crypto.ini_aad("strava", "x"), "strava"):
        with pytest.raises(ConfigError):
            _crypto.decrypt(secure, other)


def test_ini_aad_is_unambiguous() -> None:
    """Names that the .env normalization would merge get different AADs (SA-29)."""
    names = [("db", ""), ("DB", ""), ("d", "b"), ("d_b", ""), ("d", "_b"), ("db", "x"), ("dbx", "")]
    aads = {_crypto.ini_aad(s, p) for s, p in names}
    assert len(aads) == len(names)
    assert _crypto.field_aad("DB") not in aads
    with pytest.raises(ValueError):
        _crypto.ini_aad("a\0b", "")


def test_ini_moved_secure_value_is_rejected(isolated: Path) -> None:
    path = isolated / "move.ini"
    path.write_text("[db]\npassword = geheim\n", encoding="utf-8")
    sconfig.load_ini(str(path))
    text = path.read_text(encoding="utf-8")
    for renamed in (text.replace("[db]", "[DB]"), text.replace("[db]", "[d_b]")):
        path.write_text(renamed, encoding="utf-8")
        with pytest.raises(ConfigError, match="decrypt"):
            sconfig.load_ini(str(path))


def test_ini_save_keeps_unchanged_secrets(isolated: Path) -> None:
    path = isolated / "config.ini"
    path.write_text(INI, encoding="utf-8")
    cfg = sconfig.load_ini(str(path))
    first = path.read_text(encoding="utf-8")
    cfg.set("paths", "gpx_dir", "D:/Tracks")
    cfg.set("strava", "athlete", "42")
    cfg.save()
    text = path.read_text(encoding="utf-8")
    old = [line for line in first.splitlines() if "secure_password" in line]
    assert all(line in text for line in old)  # not re-encrypted
    assert text.endswith("\n[paths]\ngpx_dir = D:/Tracks\n")
    assert "\nathlete = 42\nsecure_password" in text or "athlete = 42" in text
    # changed password is re-encrypted
    cfg.set("strava", "password", "neu")
    cfg.save()
    again = sconfig.load_ini(str(path))
    assert again.get("strava", "password") == "neu"
    assert again.get("paths", "gpx_dir") == "D:/Tracks"
    assert again.get("strava", "athlete") == "42"


def test_ini_errors(isolated: Path) -> None:
    for content, reason in [
        ("key = 1\n", "outside a section"),
        ("[a]\nx=1\nX=2\n", "duplicate option"),
        ("[a]\n[a]\n", "duplicate section"),
        ("[a]\nnur text\n", "expected"),
    ]:
        path = isolated / "bad.ini"
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ConfigError, match=reason):
            sconfig.load_ini(str(path))
    cfg = sconfig.load_ini(str(isolated / "new.ini"))
    for section, key, value in [("a", "k", " x"), ("a", "k", "x\ny"), ("a]", "k", "x"), ("a", "k=", "x")]:
        with pytest.raises(ValueError):
            cfg.set(section, key, value)


@pytest.mark.parametrize("bad", ["evil\npw", "evil\rpw", "a\0b", "a\x1bb", "a\x85b", "a\u2028b", "a\tb"])
def test_ini_control_characters_in_names_are_refused(isolated: Path, bad: str) -> None:
    """Names with line breaks or control characters would break the file (SA-28)."""
    path = isolated / "names.ini"
    cfg = sconfig.load_ini(str(path))
    with pytest.raises(ValueError):
        cfg.set("s", bad, "v")
        cfg.save()
    with pytest.raises(ValueError):
        cfg.set(bad, "k", "v")
        cfg.save()
    assert not path.exists() or sconfig.load_ini(str(path)) is not None


def test_ini_control_characters_in_file_are_syntax_errors(isolated: Path) -> None:
    path = isolated / "ctl.ini"
    for content in ("[a]\nk\x1bx = 1\n", "[a\x01]\nk = 1\n", "[a]\nk\u2028x = 1\n"):
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ConfigError, match="control character"):
            sconfig.load_ini(str(path))


def test_ini_long_line_without_delimiter_is_fast() -> None:
    """The option split is linear (SA-30: the old regex needed seconds here)."""
    import time

    start = time.perf_counter()
    with pytest.raises(ConfigError):
        inifile.parse(["[a]", " " * 50 + "x" + " " * 200_000])
    assert time.perf_counter() - start < 1.0
    doc = inifile.parse(["[a]", "k :  v = w", "q=  x: y"])
    assert doc.values["a"] == {"k": "v = w", "q": "x: y"}


def test_ini_secure_missing_and_clean(isolated: Path) -> None:
    path = isolated / "c.ini"
    path.write_text(f"[db]\npassword = {MARKER}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="empty"):
        sconfig.load_ini(str(path))
    path.write_text("[db]\npassword = pw\n", encoding="utf-8")
    sconfig.load_ini(str(path))
    sconfig.load_ini(str(path), clean=True)
    assert "password = pw" in path.read_text(encoding="utf-8")


# --- paths -------------------------------------------------------------------


def test_path_outside_bases_is_refused(isolated: Path) -> None:
    outside = Path(os.path.abspath(os.sep)) / "sconfig-outside-test.ini"
    with pytest.raises(ConfigError, match="must be under"):
        sconfig.load_ini(str(outside))


def test_path_behind_symlink(isolated: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """The temp directory behind a symlink: resolved paths must still be accepted."""
    target = isolated / "real"
    target.mkdir()
    link = isolated / "link"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip("symlinks not permitted")
        import _winapi  # Windows: a junction needs no privileges

        _winapi.CreateJunction(str(target), str(link))
    cfg = sconfig.load_ini(str(link / "via-link.ini"))
    assert Path(cfg.path) == Path(os.path.realpath(target / "via-link.ini"))
    assert (target / "via-link.ini").exists()
