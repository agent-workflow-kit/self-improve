"""Refuse to exec any real external binary during tests.

Deny by default: only the running interpreter and the two fakes in ``tests/fakebin`` may be
executed, by name or by path. A bare name is resolved like ``execvp`` does, with the ``PATH`` of
the ``env`` given to the call (an empty ``env`` means an empty environment, not "unset") and
relative ``PATH`` entries and relative paths resolved against the call's ``cwd``. A bare name
that resolves to nothing is let through (the caller gets the ordinary "not found" error,
which is harmless); a name containing a separator that resolves to nothing fails closed.
Installed by an autouse fixture. The one exception to "interpreter and fakes only" is the
syntax check ``/bin/sh -n`` with exactly that argv (the script is fed on stdin), allowed through
every wrapper by one predicate (``is_syntax_check``), see
``SYNTAX_CHECK``.

Out of scope, and not caught: a child interpreter (the allowed Python, or ``sh -n`` fed a
script) that itself starts another program, code that captured an exec function before
installation (for example ``from os import posix_spawn`` at import time), ``os.fork`` followed
by an exec, ``ctypes`` calls into libc, and ``_posixsubprocess.fork_exec``. The boundary test
(``tests/test_boundary.py``) keeps product code away from all of those.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

FAKEBIN = Path(__file__).resolve().parent / "fakebin"
ALLOWED_FAKES = ("claude-session", "session-audit", "crontab", "sh")


class RealExecRefused(AssertionError):
    """A test tried to run a real external program."""


def allowed_paths() -> set[str]:
    paths = {os.path.realpath(sys.executable)}
    paths.update(os.path.realpath(FAKEBIN / name) for name in ALLOWED_FAKES)
    return paths


def _resolve(name: str, env: Any, cwd: Any) -> str | None:
    """The file ``name`` would exec, or ``None`` when it resolves to nothing."""
    base = os.fsdecode(cwd) if cwd is not None else None

    def anchored(path: str) -> str:
        return path if base is None or os.path.isabs(path) else os.path.join(base, path)

    if os.sep in name:
        candidate = anchored(name)
        return candidate if os.path.exists(candidate) else None
    for entry in os.get_exec_path(env):
        candidate = anchored(os.path.join(os.fsdecode(entry) or ".", name))
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


SYNTAX_PROGRAM = "/bin/sh"
SYNTAX_CHECK = ["/bin/sh", "-n"]
"""The only argv that may run ``/bin/sh``: parse stdin without running anything."""


def is_syntax_check(program: Any, argv: Any) -> bool:
    """True only for program ``/bin/sh`` with exactly the argv ``/bin/sh -n``. Every wrapper
    (``Popen``, ``os.exec*``, ``os.spawn*``, ``os.posix_spawn[p]``) asks this one predicate, so
    the allowance cannot differ between the spawn paths a Python build happens to use."""
    if isinstance(argv, (str, bytes)):
        return False
    try:
        return (
            os.fsdecode(program) == SYNTAX_PROGRAM
            and [  # type: ignore[arg-type]
                os.fsdecode(a) for a in argv
            ]
            == SYNTAX_CHECK
        )
    except TypeError:
        return False


def exec_argv(name: str, rest: tuple[Any, ...]) -> Any:
    """The argv an exec/spawn function was called with. ``rest`` is the positional arguments
    after the program path: a sequence for the ``v`` forms and ``posix_spawn[p]``, the
    arguments themselves (then the env for ``e`` forms) for the ``l`` forms."""
    if name.startswith(("execl", "spawnl")):
        return rest[:-1] if name.endswith(("le", "lpe")) else rest
    return rest[0] if rest else None


def exec_env(name: str, rest: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """The ``env`` an exec/spawn function was called with, or ``None`` (the process environment).
    ``rest`` is the positional arguments after the program path."""
    if name.endswith(("le", "lpe")) and name.startswith(("exec", "spawn")):
        return rest[-1] if rest else None
    if name in ("execve", "execvpe", "spawnve", "spawnvpe", "posix_spawn", "posix_spawnp"):
        return rest[1] if len(rest) > 1 else kwargs.get("env")
    return None


FAKE_CRONTAB = os.path.realpath(FAKEBIN / "crontab")


def _crontab_check(name: str, resolved: str | None) -> None:
    """Anything that is, or resolves to, a program called ``crontab`` must be the fake: by name,
    by absolute path or through a link. A bare ``crontab`` that resolves to nothing is refused
    too, so no test can reach the user's real crontab by any route this guard sees."""
    real = os.path.realpath(resolved) if resolved is not None else None
    if os.path.basename(name) == "crontab" or (real and os.path.basename(real) == "crontab"):
        if real != FAKE_CRONTAB:
            raise RealExecRefused(f"tests may not run a crontab other than the fake ({name!r})")


def check(file: object, env: Any = None, cwd: Any = None) -> None:
    """Raise ``RealExecRefused`` unless ``file`` is an allowed executable."""
    name = os.fsdecode(file)  # type: ignore[arg-type]
    resolved = _resolve(name, env, cwd)
    _crontab_check(name, resolved)
    if resolved is None:
        if os.sep in name:
            raise RealExecRefused(f"tests may not exec {name!r}: it resolves to nothing")
        return
    if os.path.realpath(resolved) not in allowed_paths():
        raise RealExecRefused(f"tests may not exec real binary {name!r} ({resolved})")


def wrap(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` (an ``os`` exec/spawn function called ``name``) behind the guard."""

    def guarded(file: Any, *a: Any, **k: Any) -> Any:
        # spawn*/exec* take (mode, path) or (path); posix_spawn takes (path, ...).
        path, rest = (a[0], a[1:]) if isinstance(file, int) and a else (file, a)
        if not is_syntax_check(path, exec_argv(name, rest)):
            check(path, exec_env(name, rest, k))
        return fn(file, *a, **k)

    return guarded


EXTRA_NAMES = ("notice-route",)
"""The only names ``allow_extra`` accepts: the sibling that a ``live`` test runs for real. Never
``crontab``, a shell, ``claude`` or anything that writes outside its own isolated files."""


def allow_extra(monkeypatch: pytest.MonkeyPatch, path: str) -> str:
    """Let the exec guard pass exactly one more real binary, for the one test that holds
    ``monkeypatch`` (the override is undone at that test's teardown, so no other test sees it).

    ``path`` must be an absolute path to a file whose base name, and whose resolved target's base
    name, are in ``EXTRA_NAMES`` (a link called ``notice-route`` to any other program is refused);
    the guard still refuses every other binary, and ``crontab`` stays refused whatever the name.
    Returns the resolved path that is now allowed."""
    real = os.path.realpath(path)
    if (
        not os.path.isabs(path)
        or os.path.basename(path) not in EXTRA_NAMES
        or os.path.basename(real) not in EXTRA_NAMES
    ):
        raise RealExecRefused(f"allow_extra: {path!r} (resolving to {real!r}) is not {EXTRA_NAMES}")
    if os.path.basename(real) == "crontab" or not os.path.isfile(real):
        raise RealExecRefused(f"allow_extra: {real!r} is not a plain program file")
    original = allowed_paths

    def widened() -> set[str]:
        return {*original(), real}

    monkeypatch.setattr(sys.modules[__name__], "allowed_paths", widened)
    return real


def install(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):  # type: ignore[type-arg, misc]
        def __init__(self, args: Any, *pargs: Any, **kwargs: Any) -> None:
            if kwargs.get("shell"):
                raise RealExecRefused("tests may not use a shell")
            argv0 = kwargs.get("executable") or (
                args if isinstance(args, (str, bytes)) else args[0]
            )
            if is_syntax_check(argv0, args):
                super().__init__(args, *pargs, **kwargs)
                return
            check(argv0, kwargs.get("env"), kwargs.get("cwd"))
            super().__init__(args, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)

    def refuse_system(*_a: Any, **_k: Any) -> int:
        raise RealExecRefused("tests may not call os.system")

    monkeypatch.setattr(os, "system", refuse_system)

    for name in (
        "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe",
        "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnle", "spawnlp",
        "spawnlpe", "posix_spawn", "posix_spawnp",
    ):  # fmt: skip
        if hasattr(os, name):
            monkeypatch.setattr(os, name, wrap(name, getattr(os, name)))
