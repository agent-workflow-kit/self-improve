from __future__ import annotations

import contextlib
import errno
import os
import pwd
import signal
import sys
import time
from datetime import UTC
from pathlib import Path

import pytest

from self_improve import gateway

from .conftest import REAL_HOME_DIR, REAL_HOME_ENV

PY = sys.executable


def py(code: str, *args: str) -> list[str]:
    return [PY, "-c", code, *args]


def pid_dead(pid: int, wait: float = 5.0) -> bool:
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


def test_missing_executable_is_a_failed_call(tmp_path: Path) -> None:
    r = gateway.run([str(tmp_path / "does-not-exist")], timeout=5)
    assert not r.ok and r.returncode is None and r.error and "FileNotFoundError" in r.error


def test_invalid_utf8_output_is_replaced_not_raised() -> None:
    r = gateway.run(py("import sys; sys.stdout.buffer.write(b'a\\xffb')"), timeout=20)
    assert r.stdout == "a�b"


GRANDCHILD = """
import subprocess, sys, time
g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
print(g.pid, flush=True)
time.sleep(120)
"""


def test_timeout_kills_the_whole_process_group() -> None:
    started = time.monotonic()
    r = gateway.run(py(GRANDCHILD), timeout=1.5, grace=0.3)
    assert r.timed_out and not r.ok
    assert time.monotonic() - started < 15
    grandchild = int(r.stdout.split()[0])  # the exact pid the child reported
    try:
        assert pid_dead(grandchild), "grandchild survived the group kill"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(grandchild, signal.SIGKILL)  # exact recorded pid only, if it survived


def test_timeout_escalates_to_sigkill_when_sigterm_is_ignored() -> None:
    code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('r', flush=True); time.sleep(120)"
    )
    r = gateway.run(py(code), timeout=3, grace=0.2)
    assert r.timed_out and r.stdout == "r\n"
    assert r.returncode == -signal.SIGKILL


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
