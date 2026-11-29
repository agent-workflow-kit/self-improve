"""Gateway for self-improve: the single boundary to the outside world.

Every subprocess, the password-database home directory, the clock and the controlling terminal
are reached through this module and nowhere else (``tests/test_boundary.py`` enforces it), so
tests substitute fakes by patching the functions here. Callers must use attribute access
(``gateway.now()``), never ``from .gateway import now``, so a patch is seen everywhere.

Commands are always argv lists, never shell strings. Untrusted or agent-generated text must go
through ``stdin`` or files, never through argv or env.
"""

from __future__ import annotations

import contextlib
import errno
import os
import pwd
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TextIO

DEFAULT_MAX_OUTPUT = 8 * 1024 * 1024
"""Per-stream cap in bytes for stdout and for stderr."""
DEFAULT_GRACE = 2.0
"""Seconds between the group SIGTERM and the group SIGKILL."""
DRAIN_SECONDS = 1.0
"""Time allowed to collect what a killed child had already written."""
TTY_PATH = "/dev/tty"

_CHUNK = 65536


class GatewayError(Exception):
    """An environment lookup that the gateway could not answer."""


class NoTerminalError(GatewayError):
    """There is no controlling terminal to open."""


@dataclass(frozen=True)
class CallResult:
    """The outcome of one external call; a call that did not finish cleanly is not ``ok``.

    ``returncode`` is the child's (negative: killed by that signal) or ``None`` when it never
    started. ``timed_out`` and ``truncated`` mean the process group was killed by the gateway.
    """

    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.truncated


def run(
    argv: list[str],
    *,
    timeout: float,
    stdin: str | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
    grace: float = DEFAULT_GRACE,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> CallResult:
    """Run ``argv`` without a shell, in its own process group, and capture bounded output.

    Past ``timeout`` seconds, or once either output stream exceeds ``max_output`` bytes, the
    child's process group gets SIGTERM, then SIGKILL after ``grace`` seconds, and the call is
    reported as failed (``timed_out`` or ``truncated``) with the output read so far.
    """
    if not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    stdin_bytes = None if stdin is None else stdin.encode("utf-8")
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL if stdin_bytes is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        return CallResult(tuple(argv), None, "", "", error=f"{type(exc).__name__}: {exc}")
    out: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    try:
        state = _pump(proc, stdin_bytes, out, max_output, deadline)
        if state == "done":
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                state = "timeout"
        if state != "done":
            _kill_group(proc, grace)
            _pump(proc, None, out, max_output, time.monotonic() + DRAIN_SECONDS)
        proc.wait()
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    return CallResult(
        tuple(argv),
        proc.returncode,
        bytes(out["stdout"][:max_output]).decode("utf-8", "replace"),
        bytes(out["stderr"][:max_output]).decode("utf-8", "replace"),
        timed_out=state == "timeout",
        truncated=state == "truncated",
    )


def _pump(
    proc: subprocess.Popen[bytes],
    stdin_bytes: bytes | None,
    out: dict[str, bytearray],
    max_output: int,
    deadline: float,
) -> str:
    """Feed stdin and read both streams until EOF; return done, timeout or truncated."""
    sel = selectors.DefaultSelector()
    pending = memoryview(stdin_bytes or b"")
    if proc.stdin is not None:
        if pending:
            os.set_blocking(proc.stdin.fileno(), False)
            sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
        else:
            proc.stdin.close()
    for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if stream is not None and not stream.closed:
            os.set_blocking(stream.fileno(), False)
            sel.register(stream, selectors.EVENT_READ, name)
    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            for key, _ in sel.select(remaining):
                if key.data == "stdin":
                    try:
                        sent = os.write(key.fd, pending[:_CHUNK])
                        pending = pending[sent:]
                    except BlockingIOError:
                        continue
                    except OSError as exc:
                        if exc.errno != errno.EPIPE:
                            raise
                        pending = pending[len(pending) :]
                    if not pending:
                        sel.unregister(key.fileobj)
                        key.fileobj.close()  # type: ignore[union-attr]
                    continue
                try:
                    data = os.read(key.fd, _CHUNK)
                except BlockingIOError:
                    continue
                if not data:
                    sel.unregister(key.fileobj)
                    continue
                buf = out[key.data]
                buf.extend(data)
                if len(buf) > max_output:
                    return "truncated"
        return "done"
    finally:
        sel.close()


def _kill_group(proc: subprocess.Popen[bytes], grace: float) -> None:
    """SIGTERM the child's process group, wait up to ``grace`` for the leader, then SIGKILL.

    The leader is not reaped until the group has been signalled, so the group id cannot have
    been reused: the only pid ever signalled is the one this call started.
    """
    pgid = proc.pid
    _signal_group(pgid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end and not _leader_exited(pgid):
        time.sleep(0.01)
    _signal_group(pgid, signal.SIGKILL)


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _leader_exited(pid: int) -> bool:
    """True once the child has exited, without reaping it (``WNOWAIT``)."""
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def home_dir() -> str:
    """The user's home directory from the password database, never from ``$HOME``."""
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as exc:
        raise GatewayError("no password-database entry for the current user") from exc


def now() -> datetime:
    """The current time, timezone-aware UTC."""
    return datetime.now(UTC)


def monotonic() -> float:
    """A monotonic clock in seconds, for deadlines."""
    return time.monotonic()


def open_tty() -> TextIO:
    """Open the controlling terminal for reading and writing.

    TODO(#33): the human confirmation adds the foreground-process-group check on top of this.
    """
    try:
        fd = os.open(TTY_PATH, os.O_RDWR | os.O_NOCTTY)
    except OSError as exc:
        raise NoTerminalError(f"cannot open {TTY_PATH}: {exc.strerror or exc}") from exc
    return os.fdopen(fd, "r+")
