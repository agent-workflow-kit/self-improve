"""The autouse guards: isolated environment and refusal to exec real binaries."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway

from . import execguard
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


def test_a_relative_executable_is_resolved_against_cwd(tmp_path: Path) -> None:
    _fake_binary(tmp_path, "crontab")
    with pytest.raises(RealExecRefused):
        subprocess.run(["./bin/crontab"], cwd=tmp_path, check=False)


def test_a_relative_executable_argument_is_resolved_against_cwd(tmp_path: Path) -> None:
    _fake_binary(tmp_path, "tmux")
    with pytest.raises(RealExecRefused):
        subprocess.run(["x"], executable="bin/tmux", cwd=tmp_path, check=False)


def test_a_relative_path_entry_is_resolved_against_cwd(tmp_path: Path) -> None:
    _fake_binary(tmp_path, "crontab")
    with pytest.raises(RealExecRefused):
        subprocess.run(["crontab"], cwd=tmp_path, env={"PATH": "bin"}, check=False)


def test_a_name_with_a_separator_that_resolves_to_nothing_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(RealExecRefused):
        subprocess.run(["./nope"], cwd=tmp_path, check=False)
    with pytest.raises(RealExecRefused):
        subprocess.run([str(tmp_path / "nope")], check=False)


def test_an_empty_env_is_an_empty_environment_not_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With env={} the child searches the default path: the guard must too, not os.environ.
    monkeypatch.setenv("PATH", str(tmp_path))  # the inherited PATH finds nothing
    with pytest.raises(RealExecRefused):
        subprocess.run(["env"], env={}, check=False)


def test_a_bare_name_that_resolves_to_nothing_is_the_ordinary_error() -> None:
    with pytest.raises(FileNotFoundError):
        subprocess.run(["definitely-not-a-real-binary-xyz"], check=False)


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


# --- the sh syntax check is allowed through every wrapper, and only that argv ---------------

SH_N = ["/bin/sh", "-n"]
REFUSED_SH = [
    ["/bin/sh", "-c", "true"],
    ["/bin/sh"],
    ["/bin/sh", "-n", "x"],
    ["/bin/sh", "-n", "-c", "true"],
    ["sh", "-n"],
]
OS_V_FORMS = ("execv", "execve", "execvp", "execvpe", "spawnv", "spawnve", "spawnvp", "spawnvpe")
OS_L_FORMS = ("execl", "execle", "execlp", "execlpe", "spawnl", "spawnle", "spawnlp", "spawnlpe")
OS_SPAWN_FORMS = ("posix_spawn", "posix_spawnp")


def _call_os_form(fn: Callable[..., Any], name: str, path: str, argv: list[str]) -> Any:
    """Call the os-level exec/spawn function ``name`` the way its signature wants."""
    env: dict[str, str] = {}
    lead: tuple[Any, ...] = (os.P_WAIT,) if name.startswith("spawn") else ()
    if name in OS_SPAWN_FORMS:
        return fn(path, argv, env)
    if name in OS_V_FORMS:
        extra = (env,) if name.endswith(("ve", "vpe")) else ()
        return fn(*lead, path, argv, *extra)
    extra = (env,) if name.endswith(("le", "lpe")) else ()
    return fn(*lead, path, *argv, *extra)


@pytest.mark.parametrize("name", [*OS_V_FORMS, *OS_L_FORMS, *OS_SPAWN_FORMS])
def test_only_the_exact_sh_n_argv_passes_every_os_wrapper(name: str) -> None:
    reached: list[str] = []
    guarded = execguard.wrap(name, lambda *a, **k: reached.append(name) or 0)
    _call_os_form(guarded, name, "/bin/sh", SH_N)
    assert reached == [name]
    for argv in REFUSED_SH:
        with pytest.raises(RealExecRefused):
            _call_os_form(guarded, name, "/bin/sh", argv)
    with pytest.raises(RealExecRefused):
        _call_os_form(guarded, name, "/usr/bin/crontab", ["crontab", "-l"])
    with pytest.raises(RealExecRefused):  # right argv, wrong program
        _call_os_form(guarded, name, "/usr/bin/env", SH_N)
    assert reached == [name]


@pytest.mark.parametrize("name", OS_SPAWN_FORMS)
def test_posix_spawn_runs_the_sh_syntax_check_for_real(name: str) -> None:
    actions = [(os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0)]
    pid = getattr(os, name)("/bin/sh", SH_N, {}, file_actions=actions)
    assert os.waitpid(pid, 0)[1] == 0


@pytest.mark.parametrize("argv", REFUSED_SH)
def test_popen_refuses_every_other_sh_argv(argv: list[str]) -> None:
    with pytest.raises(RealExecRefused):
        subprocess.run(argv, input=b"", check=False)
    with pytest.raises(RealExecRefused):
        subprocess.run(["/bin/sh", "-n"], executable="/usr/bin/env", input=b"", check=False)


def test_popen_allows_sh_n_and_refuses_a_crontab_by_absolute_path() -> None:
    assert subprocess.run(SH_N, input=b"true\n", check=False).returncode == 0
    with pytest.raises(RealExecRefused):
        subprocess.run(["/usr/bin/crontab", "-l"], check=False)


@pytest.mark.parametrize("posix_spawn", [True, False])
def test_the_cron_sh_n_helper_works_on_either_subprocess_spawn_path(
    monkeypatch: pytest.MonkeyPatch, posix_spawn: bool
) -> None:
    from .test_cron import sh_n

    with monkeypatch.context() as m:
        m.setattr(subprocess, "_USE_POSIX_SPAWN", posix_spawn)
        assert sh_n("exec true\n") == 0
        assert sh_n("if then\n") != 0
