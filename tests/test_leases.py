from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from self_improve import gateway, leases, store
from self_improve.errors import CliError

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(gateway, "now", lambda: c.now)
    return c


@pytest.fixture
def db(isolated_environment: Path) -> Iterator[store.Store]:
    with store.open_store() as s:
        yield s


def reason(exc: pytest.ExceptionInfo[CliError]) -> str:
    return exc.value.details["reason"]


def fake_other_process(monkeypatch: pytest.MonkeyPatch, pid: int = 4242) -> None:
    monkeypatch.setattr(gateway, "getpid", lambda: pid)
    monkeypatch.setattr(gateway, "process_start_token", lambda p: f"start-{p}")


def test_acquire_records_holder_and_expiry(db: store.Store, clock: Clock) -> None:
    lease = leases.acquire(db, "p1")
    assert lease.holder_pid == os.getpid()
    assert lease.expires_at == T0 + timedelta(seconds=120)
    assert lease.holder_start == gateway.process_start_token(os.getpid())
    assert leases.is_live(db, "p1")


def test_live_lease_blocks_second_acquire_even_same_process(db: store.Store, clock: Clock) -> None:
    leases.acquire(db, "p1")
    clock.advance(119)
    with pytest.raises(CliError) as exc:
        leases.acquire(db, "p1")
    assert exc.value.exit_code == 20 and reason(exc) == "already_running"


def test_different_objects_do_not_block(db: store.Store, clock: Clock) -> None:
    leases.acquire(db, "scan")
    leases.acquire(db, "prune")


def test_takeover_only_after_expiry(
    db: store.Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = leases.acquire(db, "p1")
    fake_other_process(monkeypatch)
    clock.advance(120)  # exactly at expiry: expired
    second = leases.acquire(db, "p1")
    assert second.token != first.token and second.holder_pid == 4242
    assert leases.is_live(db, "p1")


def test_dead_holder_does_not_shorten_the_wait(
    db: store.Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "getpid", lambda: 999_999_999)
    monkeypatch.setattr(gateway, "process_start_token", lambda p: None)
    leases.acquire(db, "p1")
    clock.advance(60)
    with pytest.raises(CliError):
        leases.acquire(db, "p1")


def test_renewed_lease_does_not_expire(db: store.Store, clock: Clock) -> None:
    lease = leases.acquire(db, "p1")
    for _ in range(6):  # 180 s in total, well past one expiry period
        clock.advance(leases.RENEW_SECONDS)
        renewed = leases.renew(db, lease)
        assert renewed is not None
        lease = renewed
    with pytest.raises(CliError):
        leases.acquire(db, "p1")
    assert lease.expires_at == clock.now + timedelta(seconds=120)


def test_a_lapsed_lease_renews_by_default_but_not_when_lapsed_is_refused(
    db: store.Store, clock: Clock
) -> None:
    lease = leases.acquire(db, "p1")
    clock.advance(leases.EXPIRY_SECONDS + 1)  # nobody took it over: the row is still ours
    assert leases.renew(db, lease, allow_lapsed=False) is None
    assert leases.renew(db, lease) is not None  # the default keeps the documented behavior


def test_an_unlapsed_lease_renews_when_lapsed_is_refused(db: store.Store, clock: Clock) -> None:
    lease = leases.acquire(db, "p1")
    clock.advance(leases.EXPIRY_SECONDS - 1)
    renewed = leases.renew(db, lease, allow_lapsed=False)
    assert renewed is not None and renewed.expires_at == clock.now + timedelta(seconds=120)


def test_taken_over_holder_cannot_renew_or_release(
    db: store.Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = leases.acquire(db, "p1")
    clock.advance(121)
    fake_other_process(monkeypatch, pid=old.holder_pid)  # PID reuse: same pid, new process
    monkeypatch.setattr(gateway, "process_start_token", lambda p: "other-start")
    new = leases.acquire(db, "p1")
    assert leases.renew(db, old) is None
    assert leases.release(db, old) is False
    assert leases.is_live(db, "p1")
    assert leases.release(db, new) is True
    assert not leases.is_live(db, "p1")


def test_release_then_acquire(db: store.Store, clock: Clock) -> None:
    lease = leases.acquire(db, "p1")
    assert leases.release(db, lease)
    leases.acquire(db, "p1")


def test_clock_set_back_far_lease_dies_with_holder(
    db: store.Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "getpid", lambda: 31337)
    monkeypatch.setattr(gateway, "process_start_token", lambda p: "s1")
    leases.acquire(db, "p1")
    clock.advance(-3600)  # the clock jumped back an hour: expiry is now ~1 h away
    with pytest.raises(CliError) as exc:  # holder (pid 31337, "s1") still alive: still blocks
        leases.acquire(db, "p1")
    assert reason(exc) == "already_running"
    monkeypatch.setattr(gateway, "process_start_token", lambda p: None)  # holder gone
    leases.acquire(db, "p1")


def test_clock_set_back_far_lease_with_reused_pid_is_taken(
    db: store.Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "getpid", lambda: 31337)
    monkeypatch.setattr(gateway, "process_start_token", lambda p: "s1")
    leases.acquire(db, "p1")
    clock.advance(-3600)
    monkeypatch.setattr(gateway, "process_start_token", lambda p: "s2")  # pid reused
    leases.acquire(db, "p1")


def test_clock_set_forward_expires_lease_and_holder_learns_it(
    db: store.Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = leases.acquire(db, "p1")
    clock.advance(10_000)
    fake_other_process(monkeypatch)
    leases.acquire(db, "p1")
    assert leases.renew(db, old) is None


def test_process_start_token_distinguishes_missing_and_self() -> None:
    assert gateway.process_start_token(os.getpid())
    assert gateway.process_start_token(2**22 + 12345) is None
    assert gateway.process_start_token(0) is None
    assert gateway.process_start_token(-5) is None


def test_holder_alive_matches_start_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token = gateway.process_start_token(os.getpid()) or ""
    assert leases.holder_alive(os.getpid(), token)
    assert not leases.holder_alive(os.getpid(), token + "x")


# --- real processes (run with -m process) -----------------------------------------------------

CHILD = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from self_improve import gateway, leases, store
    from self_improve.errors import CliError
    home = sys.argv[1]
    gateway.home_dir = lambda: home
    gateway.user_name = lambda: "tester"
    s = store.open_store()
    try:
        leases.acquire(s, sys.argv[2])
    except CliError as exc:
        print("blocked", exc.details["reason"])
        sys.exit(3)
    print("acquired", flush=True)
    if len(sys.argv) > 3:
        sys.stdin.readline()  # hold the lease until the parent closes our stdin
    """
)


@pytest.mark.process
def test_live_holder_in_another_process_blocks_second_process(
    isolated_environment: Path,
) -> None:
    home = str(isolated_environment)
    holder = subprocess.Popen(
        [sys.executable, "-c", CHILD, home, "p1", "hold"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "acquired"
        second = subprocess.run(
            [sys.executable, "-c", CHILD, home, "p1"],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert second.returncode == 3 and "already_running" in second.stdout
        other = subprocess.run(
            [sys.executable, "-c", CHILD, home, "p2"],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert other.returncode == 0
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=30)  # our own child, waited by exact handle


@pytest.mark.process
def test_two_processes_racing_one_lease_exactly_one_wins(isolated_environment: Path) -> None:
    home = str(isolated_environment)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, home, "race", "hold"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )  # fmt: skip
        for _ in range(3)
    ]
    try:
        first_lines = []
        for p in procs:
            assert p.stdout is not None
            first_lines.append(p.stdout.readline().strip())
        assert sum(line == "acquired" for line in first_lines) == 1
        assert sum(line.startswith("blocked") for line in first_lines) == 2
    finally:
        for p in procs:
            if p.stdin:
                p.stdin.close()
            p.wait(timeout=30)


@pytest.mark.process
def test_target_lock_blocks_across_processes(isolated_environment: Path) -> None:
    from self_improve import statedir

    state = statedir.ensure_state_dir()
    script = textwrap.dedent(
        """
        import sys
        from self_improve import gateway, statedir
        home = sys.argv[1]
        gateway.home_dir = lambda: home
        from self_improve.errors import CliError
        st = statedir.ensure_state_dir()
        try:
            with statedir.target_lock(st, "/t", timeout=0.3):
                print("locked")
        except CliError as exc:
            print("busy", exc.details["reason"])
        """
    )
    with statedir.target_lock(state, "/t", timeout=1.0):
        out = subprocess.run(
            [sys.executable, "-c", script, str(isolated_environment)],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert out.stdout.strip() == "busy already_running"
    out = subprocess.run(
        [sys.executable, "-c", script, str(isolated_environment)],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert out.stdout.strip() == "locked"


def test_acquire_rejects_empty_and_unencodable_object_ids(db: store.Store) -> None:
    for bad in ("", "a\udc80b"):
        with pytest.raises(ValueError):
            leases.acquire(db, bad)
