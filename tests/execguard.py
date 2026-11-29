"""Refuse to exec any real external binary during tests.

Deny by default: only the running interpreter and the two fakes in ``tests/fakebin`` may be
executed, by name or by absolute path. A name that resolves to nothing is let through (the
caller gets the ordinary "not found" error, which is harmless). Installed by an autouse fixture.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

FAKEBIN = Path(__file__).resolve().parent / "fakebin"
ALLOWED_FAKES = ("claude-session", "session-audit")


class RealExecRefused(AssertionError):
    """A test tried to run a real external program."""


def allowed_paths() -> set[str]:
    paths = {os.path.realpath(sys.executable)}
    paths.update(os.path.realpath(FAKEBIN / name) for name in ALLOWED_FAKES)
    return paths


def check(file: object, env: Any = None) -> None:
    """Raise ``RealExecRefused`` unless ``file`` is an allowed executable."""
    name = os.fsdecode(file)  # type: ignore[arg-type]
    if os.sep in name:
        resolved: str | None = name if os.path.exists(name) else None
    else:
        search = (env or os.environ).get("PATH", os.defpath)
        resolved = shutil.which(name, path=search)
    if resolved is None:
        return
    if os.path.realpath(resolved) not in allowed_paths():
        raise RealExecRefused(f"tests may not exec real binary {name!r} ({resolved})")


def install(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):  # type: ignore[type-arg, misc]
        def __init__(self, args: Any, *pargs: Any, **kwargs: Any) -> None:
            if kwargs.get("shell"):
                raise RealExecRefused("tests may not use a shell")
            argv0 = kwargs.get("executable") or (
                args if isinstance(args, (str, bytes)) else args[0]
            )
            check(argv0, kwargs.get("env"))
            super().__init__(args, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)

    def refuse_system(*_a: Any, **_k: Any) -> int:
        raise RealExecRefused("tests may not call os.system")

    monkeypatch.setattr(os, "system", refuse_system)

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(file: Any, *a: Any, **k: Any) -> Any:
            # spawn*/exec* take (mode, path) or (path); posix_spawn takes (path, ...).
            target = a[0] if isinstance(file, int) and a else file
            check(target)
            return fn(file, *a, **k)

        return guarded

    for name in (
        "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe",
        "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnle", "spawnlp",
        "spawnlpe", "posix_spawn", "posix_spawnp",
    ):  # fmt: skip
        if hasattr(os, name):
            monkeypatch.setattr(os, name, wrap(getattr(os, name)))
