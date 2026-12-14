"""Shared fixtures: fixed machine identity, isolated paths, collected warnings."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import sconfig
from sconfig import _crypto, _fileio, _identity

REPO_ROOT = Path(__file__).resolve().parents[2]


def _gha_escape(text: str) -> str:
    """Escape data for a GitHub Actions workflow command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def pytest_terminal_summary(terminalreporter) -> None:  # noqa: ANN001 (pytest API)
    """In GitHub Actions report failed tests as annotations (readable without
    downloading the job log)."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    for report in terminalreporter.stats.get("failed", []) + terminalreporter.stats.get("error", []):
        text = str(getattr(report, "longrepr", ""))[-3000:]
        nodeid = getattr(report, "nodeid", "pytest")
        title = _gha_escape(nodeid).replace(":", "%3A").replace(",", "%2C")  # property value
        terminalreporter.write_line(f"::error title={title}::{_gha_escape(text)}")


@pytest.fixture(scope="session")
def vectors() -> dict:
    return json.loads((REPO_ROOT / "testdata" / "vectors.json").read_text(encoding="utf-8"))


@pytest.fixture
def warnings_list() -> list[str]:
    collected: list[str] = []
    sconfig.set_warning_handler(collected.append)
    yield collected
    sconfig.set_warning_handler(None)


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Override identity 12345, config paths only under tmp_path, English texts."""
    real = Path(os.path.realpath(tmp_path))
    monkeypatch.chdir(real)
    _crypto.set_hardware_id_override(12345)
    sconfig.set_executable_root(str(real))
    _fileio.set_home_dir_for_test(str(real / "home"))
    sconfig.set_language("en")
    yield real
    _identity.hostname_func = None
    _identity.file_system_id_func = None
    _identity.v2_sources_func = None
    _crypto.set_key_file(None)
    sconfig.set_allow_weak_identity(False)
    sconfig.set_use_hostname(True)
    sconfig.set_use_file_system_id(True)
    sconfig.set_executable_root(None)
    _fileio.set_home_dir_for_test(None)
    _crypto.set_hardware_id_override(None)
    sconfig.set_warning_handler(None)
