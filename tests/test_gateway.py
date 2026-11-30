from __future__ import annotations

import contextlib
import errno
import os
import pty
import pwd
import signal
import subprocess
import sys
import termios
import time
from datetime import UTC
from pathlib import Path

import pytest

from self_improve import gateway

from .conftest import REAL_HOME_DIR, REAL_HOME_ENV

PY = sys.executable


def py(code: str, *args: str) -> list[str]:
    return [PY, "-c", code, *args]


def pid_dead(pid: int, wait: float = 30.0) -> bool:
    """True once ``pid`` is gone or a zombie (bounded wait)."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state in ("Z", "X"):
            return True
        time.sleep(0.05)
    return False


def test_run_captures_output_and_exit_code() -> None:
    r = gateway.run(
        py("import sys; print('o'); print('e', file=sys.stderr); sys.exit(3)"), timeout=20
    )
    assert (r.stdout, r.stderr, r.returncode) == ("o\n", "e\n", 3)
    assert not r.ok and not r.timed_out and not r.truncated


def test_run_ok_on_success() -> None:
    assert gateway.run(py("pass"), timeout=20).ok


def test_run_sends_stdin_larger_than_a_pipe_buffer() -> None:
    text = "é" * 400_000
    r = gateway.run(py("import sys; sys.stdout.write(sys.stdin.read())"), stdin=text, timeout=30)
    assert r.ok and r.stdout == text


def test_run_closes_stdin_when_none() -> None:
    r = gateway.run(py("import sys; print(repr(sys.stdin.read()))"), timeout=20)
    assert r.stdout == "''\n"


def test_child_that_ignores_stdin_does_not_block() -> None:
    r = gateway.run(py("pass"), stdin="x" * 2_000_000, timeout=20)
    assert r.ok


def test_argv_is_never_interpreted_by_a_shell() -> None:
    hostile = "$(echo pwned); `id` | cat > /dev/null && echo x"
    r = gateway.run(py("import sys; print(sys.argv[1])", hostile), timeout=20)
    assert r.stdout == hostile + "\n"


def test_empty_argv_is_rejected() -> None:
    with pytest.raises(ValueError):
        gateway.run([], timeout=1)


def test_missing_executable_is_a_failed_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    r = gateway.run(["definitely-not-a-real-binary-xyz"], timeout=5)
    assert not r.ok and r.returncode is None and r.error and "FileNotFoundError" in r.error


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), 86401, "5", None])
def test_a_bad_timeout_is_a_programmer_error_raised_before_spawning(bad: object) -> None:
    with pytest.raises(ValueError):
        gateway.run(py("pass"), timeout=bad)  # type: ignore[arg-type]


def test_a_bad_grace_is_a_programmer_error_too() -> None:
    with pytest.raises(ValueError):
        gateway.run(py("pass"), timeout=5, grace=float("nan"))


def test_a_zero_timeout_is_an_immediate_timeout() -> None:
    r = gateway.run(py("import time; time.sleep(120)"), timeout=0, grace=5)
    assert r.timed_out and not r.ok


NUL = "a\x00b"
LONE = "\ud800"


@pytest.mark.parametrize(
    ("argv", "stdin", "env"),
    [
        (py("pass", NUL), None, None),
        (py("pass", LONE), None, None),
        ([NUL, "-c", "pass"], None, None),
        (py("pass"), LONE, None),
        (py("pass"), None, {"K": NUL}),
        (py("pass"), None, {"K": LONE}),
    ],
    ids=["nul-argv", "surrogate-argv", "nul-exe", "surrogate-stdin", "nul-env", "surrogate-env"],
)
def test_input_that_cannot_reach_a_process_is_a_failed_call(
    argv: list[str], stdin: str | None, env: dict[str, str] | None
) -> None:
    r = gateway.run(argv, timeout=20, stdin=stdin, env=env)
    assert not r.ok and r.returncode is None and r.error
    assert "\x00" not in r.error and LONE not in r.error


def test_invalid_utf8_output_is_replaced_not_raised() -> None:
    r = gateway.run(py("import sys; sys.stdout.buffer.write(b'a\\xffb')"), timeout=20)
    assert r.stdout == "a�b"


# The child reports readiness (its pid, after installing handlers or spawning) before the test
# relies on it, and the kill is triggered by the output cap rather than a tight timeout, so a
# slow CI machine cannot make these tests flaky. Timeouts here are generous and never expire.
GRANDCHILD = """
import subprocess, sys
g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
print(g.pid, flush=True)
while True:
    sys.stdout.write('x' * 4096); sys.stdout.flush()
"""


def test_a_group_kill_takes_the_whole_process_group() -> None:
    r = gateway.run(py(GRANDCHILD), timeout=60, max_output=50_000, grace=0.3)
    assert r.truncated and not r.ok
    grandchild = int(r.stdout.split()[0])  # the exact pid the child reported
    try:
        assert pid_dead(grandchild), "grandchild survived the group kill"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(grandchild, signal.SIGKILL)  # exact recorded pid only, if it survived


ESCALATE = """
import signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('ready', flush=True)
while True:
    sys.stdout.write('x' * 4096); sys.stdout.flush()
"""


def test_a_group_kill_escalates_to_sigkill_when_sigterm_is_ignored() -> None:
    r = gateway.run(py(ESCALATE), timeout=60, max_output=50_000, grace=0.2)
    assert r.truncated and r.stdout.startswith("ready\n")
    assert r.returncode == -signal.SIGKILL


def test_the_escalation_works_without_os_waitid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "waitid", raising=False)
    r = gateway.run(py(ESCALATE), timeout=60, max_output=50_000, grace=0.2)
    assert r.truncated and r.returncode == -signal.SIGKILL


def test_without_os_waitid_the_group_gets_sigterm_then_sigkill_even_if_the_leader_dies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(os, "waitid", raising=False)
    sent: list[int] = []
    real = gateway._signal_group

    def spy(pgid: int, sig: signal.Signals) -> None:
        sent.append(sig)
        real(pgid, sig)

    monkeypatch.setattr(gateway, "_signal_group", spy)
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 4096); sys.stdout.flush()"
    r = gateway.run(py(code), timeout=60, max_output=10_000, grace=0.3)
    assert r.truncated and r.returncode == -signal.SIGTERM
    # the leader is never reaped before the final signal, so SIGKILL always follows the grace
    assert sent == [signal.SIGTERM, signal.SIGKILL]


def test_a_leader_reaped_elsewhere_is_not_signalled_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone(*_a: object, **_k: object) -> None:
        raise ChildProcessError

    monkeypatch.setattr(os, "waitid", gone, raising=False)
    sent: list[int] = []
    monkeypatch.setattr(gateway, "_signal_group", lambda pgid, sig: sent.append(sig))
    proc = subprocess.Popen(py("import time; time.sleep(120)"), start_new_session=True)
    try:
        gateway._kill_group(proc, 0.1)
    finally:
        proc.kill()
        proc.wait()
    assert sent == []  # not even the first SIGTERM: the group id may belong to someone else


def test_an_exception_after_spawn_kills_the_group_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []

    def boom(proc: subprocess.Popen[bytes], *_a: object, **_k: object) -> str:
        seen.append(proc.pid)
        raise KeyboardInterrupt

    monkeypatch.setattr(gateway, "_pump", boom)
    with pytest.raises(KeyboardInterrupt):
        gateway.run(py("import time; time.sleep(120)"), timeout=60, grace=0.2)
    try:
        assert pid_dead(seen[0]), "the child leaked after the exception"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(seen[0], signal.SIGKILL)


def test_tick_runs_while_the_child_runs_and_stops_with_it() -> None:
    ticks: list[int] = []
    code = "import time; time.sleep(0.6)"
    r = gateway.run(py(code), timeout=30, tick=lambda: ticks.append(1), tick_seconds=0.1)
    assert r.ok and 2 <= len(ticks) <= 12


def test_tick_is_not_called_when_it_is_not_given_or_the_child_is_quick() -> None:
    ticks: list[int] = []
    assert gateway.run(py("pass"), timeout=30, tick=lambda: ticks.append(1), tick_seconds=30).ok
    assert ticks == []


def test_a_tick_that_raises_leaves_no_child_behind(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    code = f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(120)"

    def tick() -> None:
        if marker.exists() and marker.read_text():
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        gateway.run(py(code), timeout=60, grace=0.2, tick=tick, tick_seconds=0.1)
    pid = int(marker.read_text())
    try:
        assert pid_dead(pid), "the child leaked after the tick raised"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), True])
def test_a_bad_tick_interval_is_a_programmer_error(bad: object) -> None:
    with pytest.raises(ValueError):
        gateway.run(py("pass"), timeout=5, tick=lambda: None, tick_seconds=bad)  # type: ignore[arg-type]


MEMBER = """
import signal, subprocess, sys
child = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"
p = subprocess.Popen([sys.executable, "-c", child])
print(p.pid, flush=True)
while True:
    sys.stdout.write('x' * 4096); sys.stdout.flush()
"""


def test_without_os_waitid_a_sigterm_ignoring_member_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(os, "waitid", raising=False)
    r = gateway.run(py(MEMBER), timeout=60, max_output=50_000, grace=0.3)
    assert r.truncated
    member = int(r.stdout.split()[0])
    try:
        assert pid_dead(member), "SIGTERM-ignoring member survived without waitid"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(member, signal.SIGKILL)


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid")
def test_a_child_that_exited_as_the_deadline_passed_is_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = "print('done', flush=True)"
    real_pump = gateway._pump

    def late(proc: subprocess.Popen[bytes], *a: object, **k: object) -> str:
        # Wait (without reaping) until the child has exited, then claim the deadline passed.
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
        real_pump(proc, *a, **k)  # type: ignore[arg-type]
        return "timeout"

    monkeypatch.setattr(gateway, "_pump", late)
    r = gateway.run(py(code), timeout=60)
    assert r.ok and not r.timed_out and r.stdout == "done\n"


def test_timeout_with_sigterm_default_reports_sigterm() -> None:
    r = gateway.run(py("import time; time.sleep(120)"), timeout=0.5, grace=5)
    assert r.timed_out and r.returncode == -signal.SIGTERM


def test_a_child_that_closes_stdout_but_keeps_running_times_out() -> None:
    code = "import os, time; os.close(1); os.close(2); time.sleep(120)"
    r = gateway.run(py(code), timeout=1, grace=0.2)
    assert r.timed_out


def test_stdout_cap_truncates_kills_and_fails_the_call() -> None:
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 4096); sys.stdout.flush()"
    r = gateway.run(py(code), timeout=30, max_output=10_000, grace=0.2)
    assert r.truncated and not r.ok and not r.timed_out
    assert 0 < len(r.stdout) <= 10_000
    assert r.returncode is not None and r.returncode < 0


def test_stderr_is_capped_too() -> None:
    code = "import sys\nwhile True:\n    sys.stderr.write('e' * 4096); sys.stderr.flush()"
    r = gateway.run(py(code), timeout=30, max_output=5_000, grace=0.2)
    assert r.truncated and len(r.stderr) <= 5_000


def test_output_exactly_at_the_cap_is_not_truncated() -> None:
    r = gateway.run(py("import sys; sys.stdout.write('x' * 1000)"), timeout=20, max_output=1000)
    assert r.ok and len(r.stdout) == 1000


def test_home_dir_comes_from_the_password_database_not_env() -> None:
    assert REAL_HOME_DIR() == pwd.getpwuid(os.getuid()).pw_dir
    assert os.environ["HOME"] != REAL_HOME_ENV  # the isolation guard changed it


def test_now_is_timezone_aware_utc() -> None:
    assert gateway.now().tzinfo is UTC


def test_monotonic_does_not_go_backwards() -> None:
    a = gateway.monotonic()
    assert gateway.monotonic() >= a


def test_open_tty_reports_a_missing_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: object, **_k: object) -> int:
        raise OSError(errno.ENXIO, "No such device or address")

    monkeypatch.setattr(os, "open", fail)
    with pytest.raises(gateway.NoTerminalError):
        gateway.open_tty()


def test_open_tty_opens_the_configured_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "tty"
    fake.write_text("yes\n")
    monkeypatch.setattr(gateway, "TTY_PATH", str(fake))
    with gateway.open_tty() as tty:
        assert tty.readline() == "yes\n"


# --- the foreground terminal (issue #33) ------------------------------------------------------


def _fake_tty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "tty"
    fake.write_text("y\n")
    monkeypatch.setattr(gateway, "TTY_PATH", str(fake))


def test_foreground_tty_needs_the_foreground_group_and_flushes_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_tty(tmp_path, monkeypatch)
    flushed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "tcgetpgrp", lambda _fd: 4242)
    monkeypatch.setattr(os, "getpgrp", lambda: 4242)
    monkeypatch.setattr(termios, "tcflush", lambda fd, how: flushed.append((fd, how)))
    with gateway.open_foreground_tty() as tty:
        assert flushed == [(tty.fileno(), termios.TCIFLUSH)]


def test_foreground_tty_refuses_a_background_group_and_closes_the_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_tty(tmp_path, monkeypatch)
    opened: list[object] = []
    real = gateway.open_tty

    def spy() -> object:
        tty = real()
        opened.append(tty)
        return tty

    monkeypatch.setattr(gateway, "open_tty", spy)
    monkeypatch.setattr(os, "tcgetpgrp", lambda _fd: 1)
    monkeypatch.setattr(os, "getpgrp", lambda: 2)
    monkeypatch.setattr(termios, "tcflush", lambda *_a: pytest.fail("flushed a background tty"))
    with pytest.raises(gateway.NotForegroundError):
        gateway.open_foreground_tty()
    assert opened and opened[0].closed  # type: ignore[attr-defined]


def test_foreground_tty_refuses_a_descriptor_that_is_not_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_tty(tmp_path, monkeypatch)  # a regular file: tcgetpgrp fails with ENOTTY
    with pytest.raises(gateway.NoTerminalError):
        gateway.open_foreground_tty()


def test_foreground_tty_refuses_when_the_flush_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_tty(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "tcgetpgrp", lambda _fd: 7)
    monkeypatch.setattr(os, "getpgrp", lambda: 7)

    def boom(*_a: object) -> None:
        raise termios.error(5, "I/O error")

    monkeypatch.setattr(termios, "tcflush", boom)
    with pytest.raises(gateway.NoTerminalError):
        gateway.open_foreground_tty()


def test_foreground_tty_reports_a_missing_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: object, **_k: object) -> int:
        raise OSError(errno.ENXIO, "No such device or address")

    monkeypatch.setattr(os, "open", fail)
    with pytest.raises(gateway.NoTerminalError):
        gateway.open_foreground_tty()


def _pty_slave(monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    master, slave = pty.openpty()
    monkeypatch.setattr(gateway, "TTY_PATH", os.ttyname(slave))
    return master, slave


def test_open_tty_works_on_a_real_unseekable_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    master, slave = _pty_slave(monkeypatch)
    try:
        with gateway.open_tty() as tty:
            tty.write("hello\n")
            tty.flush()
            assert os.read(master, 64).replace(b"\r\n", b"\n") == b"hello\n"
            os.write(master, b"y\n")
            assert tty.readline(16) == "y\n"
            fd = tty.fileno()
        with pytest.raises(OSError):
            os.fstat(fd)  # the descriptor was closed with the stream
    finally:
        os.close(master)
        os.close(slave)


def test_open_tty_closes_the_descriptor_when_the_stream_cannot_be_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_tty(tmp_path, monkeypatch)
    opened: list[int] = []
    real_open = os.open

    def spy(*a: object, **k: object) -> int:
        fd = real_open(*a, **k)  # type: ignore[arg-type]
        opened.append(fd)
        return fd

    def boom(*_a: object, **_k: object) -> None:
        raise OSError(errno.EINVAL, "bad stream")

    monkeypatch.setattr(os, "open", spy)
    monkeypatch.setattr(gateway.Terminal, "__init__", boom)
    with pytest.raises(gateway.NoTerminalError):
        gateway.open_tty()
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_the_terminal_can_discard_input_and_reports_a_refusal_as_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master, slave = _pty_slave(monkeypatch)
    try:
        with gateway.open_tty() as tty:
            os.write(master, b"stale\n")
            time.sleep(0.05)
            tty.discard_input()
            os.write(master, b"y\n")
            assert tty.readline(16) == "y\n"

            def boom(*_a: object) -> None:
                raise termios.error(5, "I/O error")

            monkeypatch.setattr(termios, "tcflush", boom)
            with pytest.raises(OSError):
                tty.discard_input()
    finally:
        os.close(master)
        os.close(slave)


# --- process_start_token ----------------------------------------------------------------------


def _fake_proc(root: Path, pid: int, comm: str, start: str) -> None:
    (root / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
    (root / "sys/kernel/random/boot_id").write_text("boot-1\n")
    (root / "self").mkdir(exist_ok=True)
    (root / "self/stat").write_text("1 (x) S 0\n")
    (root / str(pid)).mkdir()
    # fields after the command: state ppid ... starttime is the 22nd field overall
    rest = ["S"] + ["0"] * 18 + [start] + ["0"] * 5
    (root / str(pid) / "stat").write_text(f"{pid} ({comm}) " + " ".join(rest) + "\n")


def test_start_token_parses_a_command_name_with_parens_and_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_proc(tmp_path, 321, "we ird) (name )", "98765")
    monkeypatch.setattr(gateway, "PROC_ROOT", tmp_path)
    assert gateway.process_start_token(321) == "boot-1:98765"


def test_start_token_none_for_a_missing_pid_when_procfs_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_proc(tmp_path, 321, "x", "1")
    monkeypatch.setattr(gateway, "PROC_ROOT", tmp_path)
    assert gateway.process_start_token(999) is None


def test_start_token_falls_back_to_ps_without_procfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "PROC_ROOT", tmp_path / "no-proc")
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_k: object) -> gateway.CallResult:
        calls.append(argv)
        if argv[-1] == "55":
            return gateway.CallResult(tuple(argv), 0, "Mon Jun  1 12:00:00 2026\n", "")
        return gateway.CallResult(tuple(argv), 1, "", "")

    monkeypatch.setattr(gateway, "run", fake_run)
    assert gateway.process_start_token(55) == "ps:Mon Jun  1 12:00:00 2026"
    assert gateway.process_start_token(56) is None
    assert calls[0][:3] == ["ps", "-o", "lstart="]


def test_file_lock_created_under_a_restrictive_umask_is_0600(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    old = os.umask(0o277)
    try:
        with gateway.file_lock(lock, timeout=1.0):
            pass
    finally:
        os.umask(old)
    assert lock.stat().st_mode & 0o777 == 0o600
    with gateway.file_lock(lock, timeout=1.0):  # reusable
        pass


def test_a_child_that_closes_its_pipes_and_keeps_running_still_gets_ticks() -> None:
    ticks: list[int] = []
    code = "import os, time; os.close(1); os.close(2); time.sleep(0.8)"
    r = gateway.run(py(code), timeout=30, tick=lambda: ticks.append(1), tick_seconds=0.1)
    assert r.ok and len(ticks) >= 2


def test_a_tick_that_raises_after_the_pipes_closed_kills_the_group(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    code = (
        f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); "
        "os.close(1); os.close(2); time.sleep(120)"
    )

    def tick() -> None:
        if marker.exists() and marker.read_text():
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        gateway.run(py(code), timeout=60, grace=0.2, tick=tick, tick_seconds=0.1)
    pid = int(marker.read_text())
    try:
        assert pid_dead(pid), "the child leaked after the tick raised"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_a_second_signal_during_the_grace_wait_still_kills_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[int] = []
    real = gateway._signal_group
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"
    proc = subprocess.Popen(py(code), start_new_session=True)
    try:
        time.sleep(0.5)  # let the child install its handler
        with monkeypatch.context() as m:
            m.setattr(
                gateway, "_signal_group", lambda pgid, sig: (sent.append(sig), real(pgid, sig))
            )

            def interrupted(_s: float) -> None:
                raise KeyboardInterrupt

            m.setattr(gateway.time, "sleep", interrupted)
            with pytest.raises(KeyboardInterrupt):
                gateway._kill_group(proc, 5.0)
        assert sent == [signal.SIGTERM, signal.SIGKILL]
    finally:
        proc.kill()
        proc.wait()


def test_the_first_tick_after_the_pipes_close_is_not_delayed_a_whole_interval() -> None:
    stamps: list[float] = []
    code = "import os, time; time.sleep(0.9); os.close(1); os.close(2); time.sleep(1.0)"
    r = gateway.run(
        py(code), timeout=30, tick=lambda: stamps.append(time.monotonic()), tick_seconds=0.5
    )
    assert r.ok
    gaps = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
    assert gaps and max(gaps) < 0.8  # an interval is 0.5; ~2x would be ~1.0


# --- cut_output (issue #29: a hook's output is cut, the hook is not killed) --------------------


def test_cut_output_keeps_the_first_bytes_and_lets_the_child_finish() -> None:
    code = "import sys; sys.stdout.write('a' * 3000 + 'b' * 3000); sys.stderr.write('e' * 4000)"
    r = gateway.run(py(code), timeout=30, max_output=1000, cut_output=True)
    assert r.returncode == 0 and r.cut and not r.truncated and not r.timed_out
    assert r.stdout == "a" * 1000 and r.stderr == "e" * 1000


def test_cut_output_under_the_cap_is_not_cut() -> None:
    r = gateway.run(py("print('x' * 10)"), timeout=30, max_output=1000, cut_output=True)
    assert not r.cut and r.stdout == "x" * 10 + "\n"


def test_cut_output_exactly_at_the_cap_is_not_cut() -> None:
    code = "import sys; sys.stdout.write('x' * 1000)"
    r = gateway.run(py(code), timeout=20, max_output=1000, cut_output=True)
    assert not r.cut and len(r.stdout) == 1000


def test_cut_output_still_ends_a_child_that_never_stops_at_the_timeout() -> None:
    code = "import sys\nwhile True: sys.stdout.write('x' * 65536); sys.stdout.flush()"
    r = gateway.run(py(code), timeout=1.0, max_output=1000, grace=0.3, cut_output=True)
    assert r.timed_out and r.cut and len(r.stdout) == 1000


def test_cut_output_returns_after_the_leader_exits_even_if_a_child_holds_the_pipes(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "bg.pid"
    code = (
        "import os, sys, time\n"
        "if os.fork() == 0:\n"
        "    open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60); os._exit(0)\n"
        "while not os.path.exists(sys.argv[1]) or not open(sys.argv[1]).read(): time.sleep(0.01)\n"
        "sys.stdout.write('hi'); sys.stdout.flush(); os._exit(3)"
    )
    started = time.monotonic()
    try:
        r = gateway.run(py(code, str(pid_file)), timeout=30, max_output=1000, cut_output=True)
        assert time.monotonic() - started < 10.0  # not the 30 s timeout
        assert r.returncode == 3 and not r.timed_out and r.stdout == "hi"
    finally:
        with contextlib.suppress(ProcessLookupError, ValueError, FileNotFoundError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


def test_without_cut_output_an_overflow_still_kills_the_group() -> None:
    r = gateway.run(py("import sys; sys.stdout.write('x' * 5000)"), timeout=30, max_output=1000)
    assert r.truncated and not r.cut
