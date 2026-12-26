"""What the image installs beyond what the app runs on.

`uvicorn[standard]` brought four extras. Two are the HTTP parser and event loop the server
picks for itself; the other two were only carried: watchfiles, the development auto-reload,
and websockets, which answered upgrade requests from anyone for an app with no WebSocket route.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PINNED_PACKAGE = re.compile(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==", re.MULTILINE)


def _pinned(filename: str) -> set[str]:
    return set(PINNED_PACKAGE.findall((ROOT / filename).read_text(encoding="utf-8")))


@pytest.mark.parametrize("filename", ["requirements-runtime.txt", "requirements.lock"])
@pytest.mark.parametrize("package", ["watchfiles", "websockets"])
def test_packages_the_app_never_runs_are_not_installed(filename: str, package: str) -> None:
    assert package not in _pinned(filename)


@pytest.mark.parametrize("package", ["uvicorn", "uvloop", "httptools"])
def test_the_server_and_what_it_runs_on_are_still_installed(package: str) -> None:
    assert package in _pinned("requirements-runtime.txt")


def test_no_extra_brings_the_unused_packages_back() -> None:
    """`uvicorn[standard]` is how they arrived: an extra installs whatever its author lists."""
    declared = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pinned = (ROOT / "requirements-runtime.txt").read_text(encoding="utf-8")

    assert '"uvicorn[' not in declared
    assert "\nuvicorn[" not in pinned


def test_the_image_serves_no_websockets_whatever_is_installed() -> None:
    entrypoint = (ROOT / "Dockerfile").read_text(encoding="utf-8").split("ENTRYPOINT", 1)[1]
    assert '"--ws", "none"' in entrypoint
