"""Gateway for self-improve: the single boundary to the outside world.

Every subprocess, the password-database home directory, the clock and the controlling terminal
are reached through this module and nowhere else (``tests/test_boundary.py`` enforces it), so
tests substitute fakes by patching the functions here. Callers must use attribute access
(``gateway.now()``), never ``from .gateway import now``, so a patch is seen everywhere.

Commands are always argv lists, never shell strings. Untrusted or agent-generated text must go
through ``stdin`` or files, never through argv or env.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import errno
import io
import math
import os
import pwd
import selectors
import signal
import stat as stat_module
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_MAX_OUTPUT = 8 * 1024 * 1024
"""Per-stream cap in bytes for stdout and for stderr."""
DEFAULT_GRACE = 2.0
"""Seconds between the group SIGTERM and the group SIGKILL."""
DRAIN_SECONDS = 1.0
_LEADER_POLL_SECONDS = 0.05
"""Time allowed to collect what a killed child had already written."""
TTY_PATH = "/dev/tty"

_CHUNK = 65536


class GatewayError(Exception):
    """An environment lookup that the gateway could not answer."""


class NotForegroundError(GatewayError):
    """The terminal exists but this process is not its foreground process group."""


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
    cut: bool = False
    """``cut_output`` dropped output beyond the cap; the child was not killed for it."""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.truncated


MAX_TIMEOUT = 86400.0
"""Upper bound in seconds for ``timeout`` and ``grace`` (one day); larger is a programmer error."""


def _check_seconds(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number of seconds")
    if not math.isfinite(value) or value > MAX_TIMEOUT:
        raise ValueError(f"{name} must be finite and at most {MAX_TIMEOUT:.0f} seconds")


def run(
    argv: list[str],
    *,
    timeout: float,
    stdin: str | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
    grace: float = DEFAULT_GRACE,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    tick: Callable[[], None] | None = None,
    tick_seconds: float = 30.0,
    cut_output: bool = False,
) -> CallResult:
    """Run ``argv`` without a shell, in its own process group, and capture bounded output.

    Past ``timeout`` seconds, or once either output stream exceeds ``max_output`` bytes, the
    child's process group gets SIGTERM, then SIGKILL after ``grace`` seconds, and the call is
    reported as failed (``timed_out`` or ``truncated``) with the output read so far. A child
    that has already exited when the deadline passes is not a timeout.

    Contract:

    - ``timeout`` and ``grace`` are validated before anything starts: a non-finite value or one
      above ``MAX_TIMEOUT`` raises ``ValueError`` (a programmer error). Zero or negative means an
      immediate timeout.
    - A call that cannot be started returns a failed result (``returncode`` ``None`` and an
      ``error``) instead of raising: a missing executable, a NUL byte in an argument, the
      executable or an environment value, or text that cannot be encoded (lone surrogates in
      argv, env or ``stdin``). The error never repeats the argument text.
    - Any exception after the child has started (``KeyboardInterrupt`` included) first kills and
      reaps the child's process group, then propagates.
    - A clean exit is final: background descendants that outlive a clean call are not killed
      (only a timeout, the output cap or an exception kill the group). ``env=None`` inherits
      this process's environment, so callers pass an explicit minimal ``env``.
    - ``cut_output=True`` changes the cap from a kill to a cut: bytes beyond ``max_output`` on a
      stream are read and dropped, the child keeps running (the timeout still applies) and the
      result says ``cut``. Memory stays bounded by ``max_output`` per stream.
    - ``tick`` (optional) is called in the calling thread about every ``tick_seconds`` while the
      child runs (a lease renewal during a long call). An exception from it is an exception after
      spawn: the group is killed and reaped and the exception propagates.
    """
    if not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    _check_seconds("timeout", timeout)
    _check_seconds("grace", grace)
    _check_seconds("tick_seconds", tick_seconds)
    if tick is not None and tick_seconds <= 0:
        raise ValueError("tick_seconds must be positive")
    try:
        stdin_bytes = None if stdin is None else stdin.encode("utf-8")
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
        return _not_started(argv, f"{type(exc).__name__}: {exc.strerror or 'OS error'}")
    except (ValueError, UnicodeError) as exc:
        reason = "an argument, the environment or stdin cannot be passed to a process"
        return _not_started(argv, f"{type(exc).__name__}: {reason}")
    out: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    last_tick = time.monotonic()
    cut_streams: set[str] | None = set() if cut_output else None

    def pump_tick() -> None:
        nonlocal last_tick
        assert tick is not None
        tick()
        last_tick = time.monotonic()

    pump_tick_or_none = None if tick is None else pump_tick

    try:
        state = _pump(
            proc, stdin_bytes, out, max_output, deadline, pump_tick_or_none, tick_seconds,
            cut_streams,
        )  # fmt: skip
        if state == "done":
            state = _wait_ticking(proc, deadline, pump_tick_or_none, tick_seconds, last_tick)
        if state == "timeout" and _leader_state(proc.pid, proc) != "running":
            state = "done"  # the child exited as the deadline passed: not a timeout
            _pump(
                proc,
                None,
                out,
                max_output,
                time.monotonic() + DRAIN_SECONDS,
                None,
                30.0,
                cut_streams,
            )
        elif state != "done":
            _kill_group(proc, grace)
            _pump(
                proc,
                None,
                out,
                max_output,
                time.monotonic() + DRAIN_SECONDS,
                None,
                30.0,
                cut_streams,
            )
        proc.wait()
    except BaseException:
        _kill_group(proc, grace)
        with contextlib.suppress(Exception):
            proc.wait()
        raise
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
        cut=bool(cut_streams),
    )


def _wait_ticking(
    proc: subprocess.Popen[bytes],
    deadline: float,
    tick: Callable[[], None] | None,
    tick_seconds: float,
    last_tick: float,
) -> str:
    """Wait for the child after both pipes hit EOF: ``done`` or ``timeout``. ``tick`` still runs
    every ``tick_seconds`` (a child may close its pipes and keep running)."""
    next_tick = last_tick + tick_seconds  # the pump's last tick, not a fresh interval
    while True:
        now = time.monotonic()
        remaining = max(0.0, deadline - now)
        wait = remaining if tick is None else min(remaining, max(0.0, next_tick - now))
        try:
            proc.wait(timeout=wait)
            return "done"
        except subprocess.TimeoutExpired:
            pass
        if time.monotonic() >= deadline:
            return "timeout"
        if tick is not None and time.monotonic() >= next_tick:
            tick()
            next_tick = time.monotonic() + tick_seconds


def _not_started(argv: list[str], error: str) -> CallResult:
    return CallResult(tuple(argv), None, "", "", error=error)


def _pump(
    proc: subprocess.Popen[bytes],
    stdin_bytes: bytes | None,
    out: dict[str, bytearray],
    max_output: int,
    deadline: float,
    tick: Callable[[], None] | None = None,
    tick_seconds: float = 30.0,
    cut: set[str] | None = None,
) -> str:
    """Feed stdin and read both streams until EOF; return done, timeout or truncated.

    In cut mode (``cut`` is not None) the pump also watches the leader: once it has exited, the
    pipes are drained for at most ``DRAIN_SECONDS`` and the pump returns ``done`` even if a
    background descendant still holds them open (what it writes later is not read).
    """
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
    next_tick = time.monotonic() + tick_seconds
    drain_end: float | None = None
    try:
        while sel.get_map():
            now = time.monotonic()
            remaining = deadline - now
            if cut is not None:
                if drain_end is None and _leader_state(proc.pid, proc) != "running":
                    drain_end = now + DRAIN_SECONDS
                if drain_end is not None and now >= drain_end:
                    return "done"
            if remaining <= 0:
                return "timeout"
            if tick is not None and now >= next_tick:
                tick()
                next_tick = time.monotonic() + tick_seconds
                continue
            wait = remaining if tick is None else min(remaining, max(0.0, next_tick - now))
            if cut is not None:
                wait = min(wait, _LEADER_POLL_SECONDS)
            for key, _ in sel.select(wait):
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
                    if cut is None:
                        return "truncated"
                    cut.add(key.data)
                    del buf[max_output:]
        return "done"
    finally:
        sel.close()


def _kill_group(proc: subprocess.Popen[bytes], grace: float) -> None:
    """SIGTERM the child's process group, wait up to ``grace`` for the leader, then SIGKILL.

    The leader is never reaped before the final signal, so the group id cannot have been
    reused: the only pid ever signalled is the one this call started. Where ``os.waitid`` exists
    the leader's exit ends the grace early (``WNOWAIT``). Where it does not (macOS) the leader
    cannot be polled without reaping it, so the full grace is waited out and SIGKILL is always
    sent (ESRCH ignored); the leader stays an unreaped zombie until the caller's ``wait``.
    """
    pgid = proc.pid
    if _leader_state(pgid, proc) == "reaped":
        return  # reaped elsewhere: the group id may belong to someone else now
    _signal_group(pgid, signal.SIGTERM)
    end = time.monotonic() + grace
    reaped = False
    try:
        if hasattr(os, "waitid"):
            state = _leader_state(pgid, proc)
            while time.monotonic() < end and state == "running":
                time.sleep(0.01)
                state = _leader_state(pgid, proc)
            reaped = state == "reaped"
        else:
            while (left := end - time.monotonic()) > 0:
                time.sleep(min(0.01, left))
    finally:
        # a signal during the wait must still end the group (the leader is not reaped here)
        if not reaped:
            _signal_group(pgid, signal.SIGKILL)


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _leader_state(pid: int, proc: subprocess.Popen[bytes] | None = None) -> str:
    """``running``, ``exited`` (not reaped) or ``reaped`` (gone: its group id is not ours).

    Uses ``WNOWAIT`` so the leader stays unreaped; without ``os.waitid`` it can only poll
    ``proc`` (which reaps), so callers needing an unreaped leader must not call it there.
    """
    if hasattr(os, "waitid"):
        try:
            done = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return "reaped"
        return "running" if done is None else "exited"
    if proc is None:
        return "running"
    return "running" if proc.poll() is None else "reaped"


_FORBIDDEN_HOMES: set[str] = set()


def forbid_home(home: str) -> None:
    """Test-only switch: make ``home_dir()`` refuse ``home``. Nothing in product code calls it."""
    _FORBIDDEN_HOMES.add(os.path.realpath(home))


def _password_home() -> str:
    try:
        return pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError as exc:
        raise GatewayError("no password-database entry for the current user") from exc


def home_dir() -> str:
    """The user's home directory from the password database, never from ``$HOME``."""
    home = _password_home()
    if os.path.realpath(home) in _FORBIDDEN_HOMES:
        raise GatewayError(f"refusing the real home {home!r} while the test suite runs")
    return home


def xdg_state_home() -> str | None:
    """``$XDG_STATE_HOME`` when it is set and not empty, else ``None``.

    The caller decides what to do with a relative value: for target resolution a relative or
    unset value adds no refusal (the variable can only add one).
    """
    return os.environ.get("XDG_STATE_HOME") or None


def now() -> datetime:
    """The current time, timezone-aware UTC."""
    return datetime.now(UTC)


def monotonic() -> float:
    """A monotonic clock in seconds, for deadlines."""
    return time.monotonic()


class Terminal(io.TextIOWrapper):
    """The controlling terminal as text: an unseekable read/write stream over one descriptor.

    A terminal cannot seek, so this is not ``os.fdopen(fd, "r+")`` (which needs a seekable
    file). ``close`` also closes the descriptor.
    """

    def __init__(self, fd: int) -> None:
        self._fd = fd
        reader = io.FileIO(fd, "r", closefd=False)
        writer = io.FileIO(fd, "w", closefd=False)
        super().__init__(
            io.BufferedRWPair(reader, writer),  # pyright: ignore[reportArgumentType]
            encoding="utf-8",
            errors="strict",
            newline="\n",
            line_buffering=True,
        )

    def fileno(self) -> int:
        return self._fd

    def discard_input(self) -> None:
        """Drop typed-ahead input not yet read; an ``OSError`` when the terminal refuses."""
        try:
            termios.tcflush(self._fd, termios.TCIFLUSH)
        except termios.error as exc:
            raise OSError(f"pending terminal input cannot be discarded: {exc}") from exc

    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            os.close(self._fd)


def sleep(seconds: float) -> None:
    """Pause the calling thread (bounded retry loops)."""
    time.sleep(seconds)


def open_tty() -> Terminal:
    """Open the controlling terminal for reading and writing.

    Anything that reads an answer from a person uses ``open_foreground_tty`` instead.
    """
    try:
        fd = os.open(TTY_PATH, os.O_RDWR | os.O_NOCTTY)
    except OSError as exc:
        raise NoTerminalError(f"cannot open {TTY_PATH}: {exc.strerror or exc}") from exc
    try:
        return Terminal(fd)
    except (OSError, ValueError) as exc:
        os.close(fd)
        raise NoTerminalError(f"cannot use {TTY_PATH}: {exc}") from exc


def open_foreground_tty() -> Terminal:
    """The controlling terminal, only when this process is its foreground process group.

    The confirmation of ``accept`` and ``undo`` prompts here and nowhere else: never standard
    input, a pipe or the environment. ``tcgetpgrp(fd)`` must equal ``getpgrp()`` (a background
    job raises ``NotForegroundError``; a descriptor that is not a terminal, or one that cannot
    be queried or flushed, raises ``NoTerminalError``). Input typed or piped in before this
    call is discarded (``TCIFLUSH``), so a stale answer can never confirm. The caller closes the
    stream; on any error here it is already closed.
    """
    tty = open_tty()
    try:
        fd = tty.fileno()
        try:
            foreground = os.tcgetpgrp(fd) == os.getpgrp()
        except OSError as exc:
            raise NoTerminalError("the controlling terminal cannot be queried") from exc
        if not foreground:
            raise NotForegroundError("this process is not the foreground job of the terminal")
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
        except (OSError, termios.error) as exc:
            raise NoTerminalError("pending terminal input cannot be discarded") from exc
    except BaseException:
        tty.close()
        raise
    return tty


def user_name() -> str:
    """The login name from the password database, never from ``$USER``."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError as exc:
        raise GatewayError("no password-database entry for the current user") from exc


def stdin_is_tty() -> bool:
    """Whether standard input is a terminal (used only to pick the default actor)."""
    try:
        return os.isatty(0)
    except OSError:
        return False


def point_at_devnull(fd: int) -> None:
    """Make ``fd`` write to the null device, so a broken standard stream (a full disk) cannot fail
    again when the interpreter flushes it at exit. Best effort.
    """
    with contextlib.suppress(OSError):
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, fd)
        finally:
            os.close(null)


def uid() -> int:
    """The real user id whose password-database home holds the config this tool trusts."""
    return os.getuid()


@dataclass(frozen=True)
class FileRead:
    """What ``read_nofollow`` saw on one open descriptor, so a check and the read cannot diverge.

    ``regular`` is false for a FIFO, a directory or a device (``data`` is then empty and nothing
    was read). ``truncated`` means the file is longer than ``max_bytes`` (``data`` holds exactly
    ``max_bytes`` bytes).
    """

    data: bytes
    mode: int
    uid: int
    regular: bool
    truncated: bool


def read_nofollow(path: str, max_bytes: int) -> FileRead:
    """Read at most ``max_bytes`` bytes of a regular file without following a symlink.

    A symlink as the last component raises ``OSError`` with ``ELOOP`` (``O_NOFOLLOW``), a missing
    file ``FileNotFoundError``. The file is opened non-blocking so a FIFO never hangs the open,
    and ``fstat`` on the same descriptor must show a regular file before the first read. The
    mode and owner come from that descriptor, never from a separate ``stat`` of the path.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
    return _read_open(fd, max_bytes)


def read_stdin(max_bytes: int) -> tuple[bytes, bool]:
    """Read at most ``max_bytes`` bytes of standard input: ``(data, truncated)``.

    Never reads more than ``max_bytes + 1`` bytes, so an endless stream cannot exhaust memory.
    Raises ``OSError`` when standard input is closed.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    if sys.stdin is None or getattr(sys.stdin, "buffer", None) is None:
        raise OSError("standard input is closed")  # a closed descriptor 0 leaves sys.stdin None
    data = sys.stdin.buffer.read(max_bytes + 1)
    return data[:max_bytes], len(data) > max_bytes


def _read_open(fd: int, max_bytes: int) -> FileRead:
    """Read an open descriptor as ``read_nofollow`` does, and close it."""
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode):
            return FileRead(b"", info.st_mode, info.st_uid, False, False)
        chunks: list[bytes] = []
        left = max_bytes + 1
        while left > 0:
            chunk = os.read(fd, min(left, _CHUNK))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        data = b"".join(chunks)
        return FileRead(data[:max_bytes], info.st_mode, info.st_uid, True, len(data) > max_bytes)
    finally:
        os.close(fd)


def read_nofollow_below(root: str, parts: tuple[str, ...], max_bytes: int) -> FileRead:
    """Read ``root/parts[0]/.../parts[-1]`` without following a link at any component.

    ``root`` and every directory below it are opened with ``O_NOFOLLOW | O_DIRECTORY`` relative
    to the previous descriptor; the last part is opened as ``read_nofollow`` does. A symlink at
    any component raises ``OSError`` with ``ELOOP``; a missing one ``FileNotFoundError``; a
    component that is a regular file where a directory belongs ``ENOTDIR``.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    if not parts:
        raise ValueError("parts must not be empty")
    held: list[int] = []
    try:
        current = os.open(root, _NOFOLLOW_DIR)
        held.append(current)
        for name in parts[:-1]:
            try:
                nxt = os.open(name, _NOFOLLOW_DIR, dir_fd=current)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR) and stat_module.S_ISLNK(
                    os.stat(name, dir_fd=current, follow_symlinks=False).st_mode
                ):
                    raise OSError(errno.ELOOP, "a link in the path") from exc
                raise
            held.append(nxt)
            current = nxt
        fd = os.open(parts[-1], _NOFOLLOW_FILE | os.O_NOFOLLOW, dir_fd=current)
    finally:
        for h in held:
            os.close(h)
    return _read_open(fd, max_bytes)


# --- State directory, file locks and process identity (issue #6) -------------------------------
# Small helpers appended here so the store modules never touch the home, the uid, the pid, the
# process table or a locking call themselves. Tests patch them by attribute.

STATE_DIR_RELATIVE = ".local/state/self-improve"
"""The state directory below the password-database home. ``XDG_STATE_HOME`` never moves it."""
LOCK_POLL_SECONDS = 0.05


class LockTimeout(GatewayError):
    """A file lock could not be taken within its wait."""


def state_dir() -> Path:
    """``<home>/.local/state/self-improve``, from the password-database home (not checked here)."""
    return Path(home_dir()) / STATE_DIR_RELATIVE


def current_uid() -> int:
    """The effective user id that must own every file and directory of the state tree."""
    return os.geteuid()


def getpid() -> int:
    """This process's id (the lease holder)."""
    return os.getpid()


PROC_ROOT = Path("/proc")
"""The procfs mount; a module attribute so tests can point it at a fake tree."""


def process_start_token(pid: int) -> str | None:
    """An opaque token that names process ``pid``'s start, or ``None`` when no such process.

    Together with the pid it identifies one process even after the pid is reused. On Linux it is
    the boot id plus the start time in clock ticks from ``/proc/<pid>/stat``; elsewhere it is the
    ``ps`` start time (``lstart`` has a resolution of one second, so two processes with one pid
    started within the same second would share a token; reuse that fast is not expected).
    ``None`` also when the start time cannot be read.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    stat = PROC_ROOT / str(pid) / "stat"
    try:
        text = stat.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        if (PROC_ROOT / "self" / "stat").exists():
            return None  # procfs works and the process is gone
    except OSError:
        return None
    else:
        # The command name (field 2) may contain spaces and parentheses; split after the last ")".
        fields = text.rsplit(")", 1)[-1].split()
        if len(fields) < 20:
            return None
        try:
            boot = (PROC_ROOT / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except OSError:
            boot = ""
        return f"{boot}:{fields[19]}"
    result = run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        timeout=5.0,
        env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"},
    )
    started = result.stdout.strip()
    return f"ps:{started}" if result.ok and started else None


def create_private_file(path: Path) -> bool:
    """Create ``path`` empty with mode 0600, never following a symlink; ``False`` if it exists."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


@contextlib.contextmanager
def file_lock(path: Path, *, timeout: float) -> Iterator[None]:
    """Hold an exclusive ``flock`` on ``path`` (created 0600, never unlinked) for the block.

    The file is opened without following a symlink and must be a regular file owned by the
    current user with one link and mode 0600. Waits up to ``timeout`` seconds (polling,
    non-blocking), then raises ``LockTimeout``. The lock is released when the descriptor closes,
    so a crash frees it.
    Each call opens its own descriptor, so two calls in one process also exclude each other.
    """
    _check_seconds("timeout", timeout)
    import fcntl  # POSIX only; imported here so the module still imports elsewhere

    flags = os.O_RDWR | os.O_NOFOLLOW | _CLOEXEC
    fd = -1
    for _ in range(3):  # a file vanishing between the two opens is retried
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.fchmod(fd, 0o600)  # a restrictive umask may have removed owner bits
            except BaseException:
                os.close(fd)
                raise
            break
        except FileExistsError:
            pass
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR):  # a symlink or a directory in the way
                raise GatewayError("lock file is a symlink or a directory") from exc
            raise
        try:
            fd = os.open(path, flags)
            break
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR):
                raise GatewayError("lock file is a symlink or a directory") from exc
            raise
    if fd < 0:
        raise GatewayError("lock file could not be created")
    try:
        info = os.fstat(fd)
        if (
            not stat_module.S_ISREG(info.st_mode)
            or info.st_uid != current_uid()
            or info.st_nlink != 1
            or stat_module.S_IMODE(info.st_mode) != 0o600
        ):
            raise GatewayError("lock file is not a 0600 regular file owned by the user")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout("lock is held by another process") from None
                time.sleep(LOCK_POLL_SECONDS)
        yield
    finally:
        os.close(fd)


def cwd() -> str:
    """The process's working directory (absolute)."""
    try:
        return os.getcwd()
    except OSError as exc:
        raise GatewayError("the working directory is not available") from exc


# --- Append-only log files (issue #7) ----------------------------------------------------------
# ``audit.jsonl`` and ``log.jsonl`` are opened and read only here, so the no-follow, regular-file,
# owner, link-count and mode checks live in one place and apply to the opened descriptor.

LOG_FILE_MODE = 0o600


def _check_log_descriptor(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not stat_module.S_ISREG(info.st_mode)
        or info.st_uid != current_uid()
        or info.st_nlink != 1
        or stat_module.S_IMODE(info.st_mode) != LOG_FILE_MODE
    ):
        raise GatewayError("log file is not a 0600 regular file owned by the user with one link")
    return info


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def open_log_append(path: Path) -> int:
    """Open ``path`` for reading and appending (``O_APPEND``), creating it 0600; return the fd.

    Never follows a symlink (``GatewayError``), never blocks on a FIFO, and refuses anything that
    is not a regular file with one link, mode 0600 and the current owner (``GatewayError``). A
    file created here has its directory entry synced. The caller closes the descriptor.
    """
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
    created = False
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, LOG_FILE_MODE)
        created = True
    except FileExistsError:
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise GatewayError("log file is a symlink, a directory or a FIFO") from exc
            raise
    try:
        if created:
            os.fchmod(fd, LOG_FILE_MODE)  # a restrictive umask may have removed owner bits
            _fsync_directory(path.parent)
        _check_log_descriptor(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_log_from(path: Path, offset: int = 0) -> bytes | None:
    """The bytes of ``path`` from ``offset`` to the end; ``None`` when the file does not exist.

    Same checks as ``open_log_append``; read-only, so nothing is created.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise GatewayError("log file is a symlink, a directory or a FIFO") from exc
        raise
    try:
        size = _check_log_descriptor(fd).st_size
        chunks: list[bytes] = []
        position = max(offset, 0)
        while position < size:
            chunk = os.pread(fd, min(_CHUNK * 16, size - position), position)
            if not chunk:
                break
            chunks.append(chunk)
            position += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def log_size(path: Path) -> int:
    """Size in bytes of the log ``path`` (same checks as ``read_log_from``); 0 when absent."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise GatewayError("log file is a symlink, a directory or a FIFO") from exc
        raise
    try:
        return _check_log_descriptor(fd).st_size
    finally:
        os.close(fd)


# --- Safe open primitives (issue #10) ----------------------------------------------------------
# The directory-descriptor walk of ``targets.safe_open`` is built from these; nothing else opens a
# target. Each takes and returns raw descriptors so the caller owns the closing. Tests patch them
# by attribute.

_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC
# Ancestors are opened ``O_PATH`` where it exists (Linux): ``fstat``, ``openat`` and ``faccessat``
# work on it and it needs no read permission, so a traverse-only (0311) ancestor is walkable.
_WALK_DIR = _NOFOLLOW_DIR | getattr(os, "O_PATH", 0)
_NOFOLLOW_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


def open_root_dir() -> int:
    """A descriptor for ``/``, the start of every walk."""
    return os.open("/", _WALK_DIR)


def open_dir_at(dir_fd: int, name: str) -> int:
    """Open the directory ``name`` below ``dir_fd``; a symlink or a non-directory raises."""
    return os.open(name, _WALK_DIR, dir_fd=dir_fd)


def open_file_at(dir_fd: int, name: str) -> int:
    """Open ``name`` below ``dir_fd`` for reading, never following a link and never blocking."""
    return os.open(name, _NOFOLLOW_FILE, dir_fd=dir_fd)


def lstat_at(dir_fd: int, name: str) -> os.stat_result:
    """``fstatat`` of ``name`` below ``dir_fd`` without following a symlink."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def fstat_fd(fd: int) -> os.stat_result:
    """``fstat`` of an open descriptor."""
    return os.fstat(fd)


def stat_follow(path: str) -> os.stat_result | None:
    """``stat`` of ``path`` (links followed), or ``None`` when it does not exist.

    Only for identity roots, which name the real directory or file whatever the path says. A
    missing path (ENOENT, ENOTDIR) is ``None``; any other failure (EACCES, ELOOP) raises.
    """
    try:
        return os.stat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise


def read_fd(fd: int, max_bytes: int) -> bytes:
    """At most ``max_bytes + 1`` bytes from ``fd`` (the extra byte shows the cap was passed)."""
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    chunks: list[bytes] = []
    left = max_bytes + 1
    while left > 0:
        chunk = os.read(fd, min(left, _CHUNK))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def dir_writable(dir_fd: int) -> bool:
    """Whether the effective user may create and remove entries in the directory ``dir_fd``."""
    return os.access(".", os.W_OK | os.X_OK, dir_fd=dir_fd, effective_ids=True)


def close_fd(fd: int) -> None:
    """Close a descriptor opened by the functions above."""
    os.close(fd)


# --- Write-sequence primitives (issue #34) -----------------------------------------------------
# Everything ``apply.py`` does to a user file or to the pre-image copy goes through these (the only
# module that writes user files does not open, write or rename anything itself), so tests inject a
# fault at any single step. Each takes a directory descriptor; no path is ever re-resolved.

RENAME_EXCHANGE = 2
"""``renameat2`` flag: swap the two names atomically (Linux)."""
UNSUPPORTED_EXCHANGE_ERRNOS = frozenset(
    {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
)
"""What a kernel or filesystem without the exchange answers; nothing was renamed."""
_FILE_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC


def _renameat2_function() -> Any:
    """The libc ``renameat2`` (glibc 2.28+, musl), or ``None`` (macOS, old libc, no libc)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        lib = ctypes.CDLL(None, use_errno=True)
        function = lib.renameat2
    except (OSError, AttributeError):
        return None
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    return function


def exchange_supported() -> bool:
    """Whether this platform can ask for ``RENAME_EXCHANGE`` at all.

    A filesystem may still refuse it at run time (``rename_exchange_at`` then raises one of
    ``UNSUPPORTED_EXCHANGE_ERRNOS``); this answers only for the platform and the C library, and
    is what ``validate`` and the review view use for ``weaker_apply_guarantee``.
    """
    return _renameat2_function() is not None


def open_sync_dir_at(dir_fd: int, name: str) -> int:
    """Open the directory ``name`` below ``dir_fd`` readable (so it can be ``fsync``-ed),
    never following a link. ``name`` may be ``"."``."""
    return os.open(name, _NOFOLLOW_DIR, dir_fd=dir_fd)


def open_sync_dir_path(path: str) -> int:
    """Open the directory ``path`` readable; the last component is never followed (ancestors
    may be links, as for the state directory)."""
    return os.open(path, _NOFOLLOW_DIR)


def mkdir_at(dir_fd: int, name: str, mode: int) -> None:
    """Create the directory ``name`` below ``dir_fd``; ``FileExistsError`` when it exists."""
    os.mkdir(name, mode, dir_fd=dir_fd)


def create_excl_at(dir_fd: int, name: str, mode: int) -> int:
    """Create ``name`` below ``dir_fd`` for writing: ``O_EXCL | O_NOFOLLOW``, never an existing
    file or link (``FileExistsError``)."""
    return os.open(name, _FILE_CREATE, mode, dir_fd=dir_fd)


def write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` (partial writes are continued; no progress is ``EIO``)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "a write made no progress")
        view = view[written:]


def read_fd_from_start(fd: int, max_bytes: int) -> bytes:
    """``read_fd`` after seeking to the start of the file."""
    os.lseek(fd, 0, os.SEEK_SET)
    return read_fd(fd, max_bytes)


def fchmod_fd(fd: int, mode: int) -> None:
    """``fchmod``."""
    os.fchmod(fd, mode)


def fchown_group_fd(fd: int, gid: int) -> None:
    """Give the file ``gid`` (the owner stays); ``PermissionError`` when we may not."""
    os.fchown(fd, -1, gid)


def fsync_fd(fd: int) -> None:
    """``fsync`` a file or a directory descriptor."""
    os.fsync(fd)


def rename_at(dir_fd: int, source: str, target: str) -> None:
    """``renameat`` inside one directory: ``target`` is replaced if it exists."""
    os.rename(source, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def list_dir_fd(dir_fd: int) -> list[str]:
    """The names in the directory ``dir_fd`` (without ``.`` and ``..``)."""
    return os.listdir(dir_fd)


def rename_exchange_at(dir_fd: int, first: str, second: str) -> None:
    """Swap the names ``first`` and ``second`` below ``dir_fd`` atomically (``renameat2`` with
    ``RENAME_EXCHANGE``). Raises ``OSError``; ``UNSUPPORTED_EXCHANGE_ERRNOS`` mean the platform
    or the filesystem cannot, and nothing was renamed."""
    function = _renameat2_function()
    if function is None:
        raise OSError(errno.ENOSYS, "renameat2 is not available")
    while True:
        result = function(dir_fd, os.fsencode(first), dir_fd, os.fsencode(second), RENAME_EXCHANGE)
        if result == 0:
            return
        code = ctypes.get_errno()
        if code != errno.EINTR:
            raise OSError(code, os.strerror(code))


# --- The crontab (issue #39) ------------------------------------------------------------------
# The only place that runs ``crontab``. The text is bytes both ways (a user's crontab need not be
# UTF-8 and is carried through unchanged) and travels on stdin and stdout, never in argv.

CRONTAB_PROGRAM = "crontab"
"""Looked up on ``PATH`` like ``execvp`` does; tests put a fake first (``tests/fakebin``)."""
CRONTAB_TIMEOUT = 30.0
CRONTAB_MAX_BYTES = 1024 * 1024
"""Per-stream cap: a larger crontab is reported as truncated and must never be written back."""


@dataclass(frozen=True)
class CrontabResult:
    """The outcome of one ``crontab`` call; only ``ok`` means the call finished cleanly."""

    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    truncated: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.truncated


def _crontab_env() -> dict[str, str]:
    """A small environment: ``PATH`` for the lookup and the C locale, so the "no crontab"
    message is not translated. Nothing from the caller's other variables is passed on. The
    ``PATH`` keeps absolute entries only (an unset, empty or relative entry would make the
    lookup search the working directory) and falls back to ``os.defpath``."""
    entries = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e.startswith("/")]
    path = os.pathsep.join(entries) or os.defpath
    return {"PATH": path, "LC_ALL": "C", "LANG": "C", "HOME": home_dir()}


def _crontab_call(args: list[str], data: bytes | None) -> CrontabResult:
    argv = [CRONTAB_PROGRAM, *args]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_crontab_env(),
            start_new_session=True,
        )
    except OSError as exc:
        return CrontabResult(None, b"", b"", error=type(exc).__name__)
    out: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + CRONTAB_TIMEOUT
    try:
        state = _pump(proc, data, out, CRONTAB_MAX_BYTES, deadline)
        if state == "done":
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                state = "timeout"
        if state != "done":
            _kill_group(proc, DEFAULT_GRACE)
        proc.wait()
    except BaseException:
        _kill_group(proc, DEFAULT_GRACE)
        with contextlib.suppress(Exception):
            proc.wait()
        raise
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    return CrontabResult(
        proc.returncode,
        bytes(out["stdout"]),
        bytes(out["stderr"][:CRONTAB_MAX_BYTES]),
        timed_out=state == "timeout",
        truncated=state == "truncated",
    )


def crontab_read() -> CrontabResult:
    """``crontab -l``. Reading a non-zero exit (no crontab yet) is the caller's job."""
    return _crontab_call(["-l"], None)


def crontab_write(data: bytes) -> CrontabResult:
    """``crontab -`` with ``data`` on stdin: replaces the user's crontab."""
    return _crontab_call(["-"], data)


# --- Randomness and private staged files (issue #25) -------------------------------------------
# The only place that reads the OS random source for tokens and that creates the staged run
# files. Everything is relative to a directory descriptor and never follows a link, so a swapped
# component can only fail, never redirect a write. Tests patch ``random_bytes`` by attribute.

RANDOM_MIN_BYTES = 16
"""128 bits: the least a token or a fence id may be drawn from."""
_PRIVATE_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NOCTTY | _CLOEXEC
_PRIVATE_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NOCTTY | _CLOEXEC


def random_bytes(count: int) -> bytes:
    """``count`` bytes (at least ``RANDOM_MIN_BYTES``) from the operating system's random source."""
    if isinstance(count, bool) or not isinstance(count, int) or count < RANDOM_MIN_BYTES:
        raise ValueError(f"at least {RANDOM_MIN_BYTES} random bytes are needed")
    return os.urandom(count)


def random_token(count: int = 24) -> str:
    """A URL-safe token of ``[A-Za-z0-9_-]`` drawn from ``count`` random bytes (no padding)."""
    raw = random_bytes(count)
    if len(raw) != count:  # a patched source must keep the contract
        raise ValueError("the random source returned the wrong number of bytes")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def open_private_dir(path: str) -> int:
    """Open the existing directory ``path`` (its last component is never a symlink) for use as a
    directory descriptor; it must be owned by this user and have mode 0700, else ``OSError``."""
    fd = os.open(path, _PRIVATE_DIR)
    try:
        _check_private_dir(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_private_dir(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat_module.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat_module.S_IMODE(info.st_mode) != 0o700
    ):
        raise PermissionError(errno.EACCES, "not a private directory of this user")


def make_private_dir_at(dir_fd: int, name: str, *, exist_ok: bool = False) -> int:
    """Create (or, with ``exist_ok``, reopen) the 0700 directory ``name`` below ``dir_fd`` and
    return a descriptor for it. A link, a foreign owner or another mode is ``OSError``."""
    try:
        os.mkdir(name, 0o700, dir_fd=dir_fd)
    except FileExistsError:
        if not exist_ok:
            raise
    fd = os.open(name, _PRIVATE_DIR, dir_fd=dir_fd)
    try:
        if os.fstat(fd).st_mode & 0o7777 != 0o700 and os.fstat(fd).st_uid == os.geteuid():
            os.fchmod(fd, 0o700)  # a directory this call just made, under a strict umask
        _check_private_dir(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_private_dir_at(dir_fd: int, name: str) -> int:
    """Open the existing 0700 directory ``name`` below ``dir_fd`` without following a link."""
    fd = os.open(name, _PRIVATE_DIR, dir_fd=dir_fd)
    try:
        _check_private_dir(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_private_file_at(dir_fd: int, name: str, data: bytes) -> None:
    """Create ``name`` below ``dir_fd`` with mode 0600 (``O_EXCL``, never following a link) and
    write ``data``; an existing name is ``FileExistsError``. The file is single-linked and
    complete (or removed again) when this returns."""
    if "/" in name or name in ("", ".", ".."):
        raise ValueError("a staged file name is one path component")
    fd = os.open(name, _PRIVATE_NEW_FILE, 0o600, dir_fd=dir_fd)
    try:
        os.fchmod(fd, 0o600)  # the mode argument is cut by the umask only, never widened
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=dir_fd)
        raise
    os.close(fd)


def list_dir_at(dir_fd: int) -> list[str]:
    """The entry names of the directory open as ``dir_fd``, sorted (``.`` and ``..`` excluded)."""
    return sorted(os.listdir(dir_fd))


def unlink_at(dir_fd: int, name: str) -> None:
    """Remove the file ``name`` below ``dir_fd``; absent is fine, a directory is refused."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=dir_fd)


def rmdir_at(dir_fd: int, name: str) -> bool:
    """Remove the empty directory ``name`` below ``dir_fd``; ``False`` when it is absent or not
    empty (nothing else is removed)."""
    try:
        os.rmdir(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False
        raise
    return True
