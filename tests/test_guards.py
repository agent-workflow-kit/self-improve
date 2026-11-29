"""The autouse guards: isolated environment and refusal to exec real binaries."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from self_improve import gateway

from .conftest import REAL_HOME_ENV
from .execguard import RealExecRefused


def test_environment_is_isolated(isolated_environment: Path) -> None:
    home = str(isolated_environment)
    assert os.environ["HOME"] == home != REAL_HOME_ENV
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        assert os.environ[var].startswith(home)
    assert gateway.home_dir() == home


def _fake_binary(tmp_path: Path, name: str) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    exe = d / name
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    return exe


@pytest.mark.parametrize("name", ["crontab", "tmux", "claude", "git", "gh"])
def test_a_real_binary_found_by_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _fake_binary(tmp_path, name)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    with pytest.raises(RealExecRefused):
        subprocess.run([name, "config", "--global", "x", "y"], check=False)


def test_a_real_binary_by_absolute_path_is_refused() -> None:
    with pytest.raises(RealExecRefused):
        subprocess.run(["/usr/bin/env", "true"], check=False)


def test_explicit_executable_argument_is_checked(tmp_path: Path) -> None:
    exe = _fake_binary(tmp_path, "tmux")
    with pytest.raises(RealExecRefused):
        subprocess.run([sys.executable, "-c", "pass"], executable=str(exe), check=False)


def test_shell_use_is_refused() -> None:
    with pytest.raises(RealExecRefused):
        subprocess.run("echo hi", shell=True, check=False)


def test_os_level_exec_paths_are_refused() -> None:
    with pytest.raises(RealExecRefused):
        os.system("true")
    with pytest.raises(RealExecRefused):
        os.execv("/usr/bin/env", ["env"])
    with pytest.raises(RealExecRefused):
        os.posix_spawn("/usr/bin/env", ["env"], {})
    with pytest.raises(RealExecRefused):
        os.spawnv(os.P_WAIT, "/usr/bin/env", ["env"])


def test_the_interpreter_and_the_fakes_are_allowed(fakebin: Path) -> None:
    assert subprocess.run([sys.executable, "-c", "pass"], check=False).returncode == 0
    r = gateway.run([str(fakebin / "claude-session"), "--version"], timeout=20)
    assert r.returncode == 0
