# sconfig (Python)

Python variant of [sconfig](https://github.com/janmz/sconfig): config files
(`.env` and INI) with transparent, machine-bound password encryption.

Passwords entered in plaintext are encrypted on the next load (AES-256-GCM,
v3 format shared with Go and PHP) and replaced by a marker text in the file.
The program gets the plaintext in memory. The key is derived from the machine
identity, the host name and the file system of the config file; nothing has
to be stored or entered.

## Installation

Requires Python 3.10 or newer. Install from the Git repository (subdirectory
`python`), e.g. with uv:

```bash
uv add "sconfig @ git+https://github.com/janmz/sconfig@v3.2.0#subdirectory=python"
```

or with pip:

```bash
pip install "sconfig @ git+https://github.com/janmz/sconfig@v3.2.0#subdirectory=python"
```

The only dependency is `cryptography`.

## INI files

```python
import sconfig

cfg = sconfig.load_ini("config.ini")
password = cfg.get("strava", "password")        # decrypted
port = cfg.get_int("email", "smtp_port", 587)
cfg.set("paths", "gpx_dir", "D:/Tracks")
cfg.save()                                       # encrypts passwords again
```

Password pairs per section: `password` / `secure_password` and
`<name>_password` / `<name>_secure_password` (e.g. `sender_password`). The
encrypted value is bound to the exact section and name (case of the section
included), so it cannot be copied to another key or section. INI values
cannot be used in `.env` files and vice versa.

New config files and key files are readable only by the owner (Windows:
ACL for owner, SYSTEM and Administrators; elsewhere mode 0600). Option and
section names must not contain control characters.

Example before the first load:

```ini
[email]
sender_password = my secret
```

after the first load:

```ini
[email]
sender_password = Enter new password here
sender_secure_password = v3:fsid,hostname,machineguid,machtype,smbiosuuid:…
```

To change a password, replace the marker text with the new plaintext.

The INI dialect is that of `configparser` with default settings (`=` or `:`,
full-line comments with `#` or `;`, case-insensitive keys, continuation
lines, no interpolation). Comments, blank lines and spacing are preserved
when the file is written. Duplicate sections or keys are errors.

## .env files

```python
env = sconfig.load_env(".env", export=True)
db_password = env.get("DB_PASSWORD")
```

Same format and password pairs as the PHP variant (`<NAME>_PASSWORD` /
`<NAME>_SECURE_PASSWORD`), so files can be shared between PHP and Python
programs on the same machine. `export=True` writes the values to
`os.environ` (passwords only with `export_passwords=True`).

## Settings

| Function | Purpose |
| --- | --- |
| `set_key_file(path)` | Additional secret key file (created if missing) |
| `set_use_hostname(False)` | Values survive a rename of the computer |
| `set_use_file_system_id(False)` | Values survive moving the file |
| `set_allow_weak_identity(True)` | Allow machines without machine ID |
| `set_warning_handler(func)` | Receive warnings (default: logging) |
| `set_executable_root(dir)` | Additional allowed base directory |
| `set_language("de")` | Message language (default from `LANG`) |
| `debug_sources(path)` | Masked identity sources for diagnostics |

Config paths must lie under the directory of the main script, the current
working directory or the home directory (symbolic links are resolved).

## Notes

- Values are bound to this machine, its host name and the drive of the
  config file. After renaming the computer or moving the file to another
  drive, enter the passwords again in plaintext.
- Legacy values from before version 3.0.0 (no `v2:`/`v3:` prefix) are not
  supported: load the file once with the Go or PHP variant to migrate them.

## Development

```bash
cd python
uv sync
uv run ruff check src tests
uv run pytest -q
```

The known-answer vectors in `../testdata/vectors.json` are shared with the
Go and PHP tests.
