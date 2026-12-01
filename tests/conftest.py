from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from self_improve import gateway

from . import execguard, homeguard, liveworld
from .fakes import CONFIG_ENV, FakeScript
from .golden import Golden

REAL_ENVIRON = dict(os.environ)
"""Captured at import, before the per-test scrub of ``CLAUDE*`` and ``SELF_IMPROVE*`` names: the
live modules read their opt-in and login variables from here."""

REAL_HOME = gateway._password_home()
"""The real home, captured before any test runs."""
gateway.forbid_home(REAL_HOME)  # from here on gateway.home_dir() raises for it, fixture or not
REAL_HOME_DIR = gateway._password_home
"""The unpatched password-database lookup, for the tests that check it."""
_BASELINE = homeguard.snapshot(REAL_HOME)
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
def real_home_untouched(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail the test that changed anything under the real state or config directory."""
    yield
    global _BASELINE
    changed = homeguard.diff(_BASELINE, homeguard.snapshot(REAL_HOME))
    if changed:
        _BASELINE = homeguard.snapshot(REAL_HOME)  # blame this test only, not every later one
        _VIOLATIONS.extend(changed)
        pytest.fail(
            f"{request.node.nodeid} changed the real home (or something else did): {changed}",
            pytrace=False,
        )


_VIOLATIONS: list[str] = []


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _VIOLATIONS:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def refuse_real_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    execguard.install(monkeypatch)


@pytest.fixture(scope="session")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[liveworld.World]:
    """The one private root, ledger, report and cleanup of a billed live run (``make live``).
    Only the ``live`` modules ask for it; it skips or refuses before anything is billed."""
    yield from liveworld.build(tmp_path_factory, REAL_ENVIRON, REAL_HOME)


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


@pytest.fixture
def fake_shell(fakebin: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hooks run through ``tests/fakebin/sh`` (a statement fake) instead of ``/bin/sh``."""
    from self_improve import hooks

    path = fakebin / "sh"
    monkeypatch.setattr(hooks, "SHELL", str(path))
    return path
