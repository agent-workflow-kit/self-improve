from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from self_improve import gateway

from . import execguard
from .fakes import CONFIG_ENV, FakeScript
from .golden import Golden

REAL_HOME_DIR = gateway.home_dir
"""The unpatched gateway function, for the one test that checks it."""
REAL_HOME_ENV = os.environ.get("HOME")

_SCRUBBED_PREFIXES = ("CLAUDE", "CSESSION", "SELF_IMPROVE", "SESSION_AUDIT", "XDG_", "GIT_")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--update-golden", action="store_true", help="rewrite golden files")


@pytest.fixture(autouse=True)
def isolated_environment(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Point HOME, the XDG dirs and the gateway (home, user name, terminal) at a private tree."""
    root = tmp_path_factory.mktemp("isolated")
    for name in list(os.environ):
        if name.startswith(_SCRUBBED_PREFIXES):
            monkeypatch.delenv(name)
    home = root / "home"
    for sub in ("", ".config", ".local/state", ".local/share", ".cache", "tmp"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local/state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("TMPDIR", str(home / "tmp"))
    monkeypatch.setattr(gateway, "home_dir", lambda: str(home))
    monkeypatch.setattr(gateway, "user_name", lambda: "tester")
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: False)
    return home


@pytest.fixture(autouse=True)
def refuse_real_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    execguard.install(monkeypatch)


@pytest.fixture
def golden(request: pytest.FixtureRequest) -> Golden:
    return Golden(update=bool(request.config.getoption("--update-golden")))


@pytest.fixture
def fakebin(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the fakes (and only the interpreter's directory, for their shebang) on PATH."""
    path = os.pathsep.join([str(execguard.FAKEBIN), str(Path(sys.executable).parent)])
    monkeypatch.setenv("PATH", path)
    return execguard.FAKEBIN


@pytest.fixture
def fake_script(
    fakebin: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> FakeScript:
    root = tmp_path_factory.mktemp("fakescript")
    script = FakeScript(root / "script.json", root / "calls.jsonl")
    monkeypatch.setenv(CONFIG_ENV, str(script.path))
    return script
