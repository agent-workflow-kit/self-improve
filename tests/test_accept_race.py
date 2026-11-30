# ruff: noqa: F811, F401
"""Real processes racing on one proposal and one file (issue #36; run with ``-m process``).

Two forked processes each run the real CLI against one private state directory. A pipe releases
them together and a per-round delay on the second one moves where the two meet, so the rounds
cover different interleavings; whichever interleaving happens, the invariants must hold:

* at most one writer: the file is the old bytes or exactly one complete new version;
* no lost update, no mix of two edits;
* no ``applies`` row and no lease left, no temporary file left;
* the audit file pairs every ``attempted`` with exactly one outcome;
* the final proposal states agree with the file and the audit file.

The loser of a race exits 20 (``already_running``, ``not_ready``, ``stale``) or 10 (the proposal
is already in the requested state: it arrived after the winner finished) and writes nothing.
"""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest

from self_improve import audit, cli, gateway, store

from .raceutil import PID2, POST2, accept_argv, invariants, plan_hash, second, state_of, undo_argv
from .test_accept import PID, POST, PRE, ready
from .test_apply import (  # noqa: F401  (fixtures)
    audit_records,
    clock,
    db,
    no_tty,
    target,
)

pytestmark = pytest.mark.process

ROUNDS = 5
DELAYS = [0.0, 0.0, 0.004, 0.012, 0.03]
LOSER_CODES = (10, 20)


def run_pair(
    first: list[str], second_argv: list[str], delay: float, out: Path
) -> tuple[tuple[int, str], tuple[int, str]]:
    """Fork two children that wait for one release byte, run ``cli.main`` and exit with its
    code; the second sleeps ``delay`` first. Returns each exit code and its standard output."""
    release_r, release_w = os.pipe()
    pids: list[int] = []
    for index, argv in enumerate((first, second_argv)):
        pid = os.fork()
        if pid == 0:  # a child: never returns into pytest
            code = 99
            try:
                os.read(release_r, 1)
                if index and delay:
                    gateway.sleep(delay)
                fd = os.open(out / f"out{index}", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.dup2(fd, 1)
                os.dup2(fd, 2)
                code = cli.main(argv)
            except BaseException:  # noqa: BLE001
                code = 98
            finally:
                os._exit(code)
        pids.append(pid)
    os.write(release_w, b"gg")
    os.close(release_r)
    os.close(release_w)
    codes: list[int] = []
    for pid in pids:
        codes.append(wait_for(pid))
    return (
        (codes[0], (out / "out0").read_text()),
        (codes[1], (out / "out1").read_text()),
    )


def wait_for(pid: int, seconds: float = 60.0) -> int:
    """Wait for exactly this child; past the deadline end exactly this child and fail."""
    deadline = gateway.monotonic() + seconds
    while gateway.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
        gateway.sleep(0.01)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    pytest.fail(f"racer {pid} did not finish")


def last_json(text: str) -> dict[str, Any]:
    lines = [ln for ln in text.strip().splitlines() if ln.startswith("{")]
    return json.loads(lines[-1]) if lines else {}


def results(records: list[dict[str, Any]]) -> list[str]:
    return [r["result"] for r in records]


@pytest.fixture
def rounds(isolated_environment: Path, tmp_path: Path) -> Any:
    """``(target, out directory)`` per round, a fresh file and proposals each time."""

    def make(index: int) -> tuple[Path, Path]:
        path = isolated_environment / "w" / f"r{index}" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(PRE)
        path.chmod(0o644)
        out = tmp_path / f"out{index}"
        out.mkdir()
        return path, out

    return make


def reopen() -> store.Store:
    return store.open_store()


def test_two_accepts_of_one_proposal(db: store.Store, rounds: Any) -> None:
    db.close()
    for i in range(ROUNDS):
        path, out = rounds(i)
        pid = f"sp-aaaaaaa{'abcde'[i]}"
        with reopen() as setup:
            ready(setup, path, pid)
        argv = accept_argv(path, pid)
        n0 = len(audit.read(0))
        (c0, _), (c1, _) = run_pair(argv, argv, DELAYS[i], out)
        with reopen() as check:
            records = invariants(check, path)[n0:]
            assert sorted([c0, c1])[0] == 0 and sorted([c0, c1])[1] in LOSER_CODES, (c0, c1)
            assert path.read_text() == POST and state_of(check, pid) == "applied"
            assert results(records) == ["attempted", "applied"]


def test_accept_against_reject(db: store.Store, rounds: Any) -> None:
    db.close()
    seen = set()
    for i in range(ROUNDS):
        path, out = rounds(i)
        pid = f"sp-aaaaaab{'abcde'[i]}"
        with reopen() as setup:
            ready(setup, path, pid)
        acc = accept_argv(path, pid)
        n0 = len(audit.read(0))
        (ca, _), (cr, _) = run_pair(acc, ["--json", "reject", pid], DELAYS[i], out)
        with reopen() as check:
            records = invariants(check, path)[n0:]
            state = state_of(check, pid)
            assert (ca, cr, state) in {(0, 20, "applied"), (0, 10, "applied"), (20, 0, "rejected")}
            assert path.read_text() == (POST if state == "applied" else PRE)
            assert results(records) == (["attempted", "applied"] if state == "applied" else [])
            seen.add(state)
    assert seen  # (which one wins is the race; both are correct)


def test_accept_against_undo(db: store.Store, rounds: Any) -> None:
    db.close()
    for i in range(ROUNDS):
        path, out = rounds(i)
        pid = f"sp-aaaaaac{'abcde'[i]}"
        with reopen() as setup:
            ready(setup, path, pid)
        acc = accept_argv(path, pid)
        und = undo_argv(path, pid)
        n0 = len(audit.read(0))
        (ca, _), (cu, _) = run_pair(acc, und, DELAYS[i], out)
        with reopen() as check:
            records = invariants(check, path)[n0:]
            state = state_of(check, pid)
            # an undo needs an applied proposal: it either found none (refused, nothing written),
            # or ran after the accept finished (a second, complete, paired write)
            if cu == 0:
                assert (ca, state, path.read_text()) == (0, "undone", PRE)
                assert results(records) == ["attempted", "applied", "attempted", "undone"]
            else:
                assert (ca, cu, state, path.read_text()) == (0, 20, "applied", POST)
                assert results(records) == ["attempted", "applied"]


def test_accept_against_edit(
    db: store.Store, rounds: Any, tmp_path: Path, fake_script: Any
) -> None:
    db.close()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("shorter\n")
    for i in range(ROUNDS):
        path, out = rounds(i)
        pid = f"sp-aaaaaad{'abcde'[i]}"
        with reopen() as setup:
            ready(setup, path, pid)
        acc = accept_argv(path, pid)
        edt = ["--json", "edit", pid, "--prompt-file", str(prompt)]
        n0 = len(audit.read(0))
        (ca, _), (ce, _) = run_pair(acc, edt, DELAYS[i], out)
        with reopen() as check:
            records = invariants(check, path)[n0:]
            assert ce != 0  # there is no drafting session here: the edit can never succeed
            assert ca in (0, 20)  # 20: the edit's lease was live when the accept looked
            if ca == 0:
                assert (path.read_text(), state_of(check, pid)) == (POST, "applied")
                assert results(records) == ["attempted", "applied"]
            else:
                assert (path.read_text(), state_of(check, pid), records) == (PRE, "ready", [])


def test_accept_against_prune(db: store.Store, rounds: Any) -> None:
    db.close()
    for i in range(ROUNDS):
        path, out = rounds(i)
        pid = f"sp-aaaaaae{'abcde'[i]}"
        with reopen() as setup:
            ready(setup, path, pid)
        acc = accept_argv(path, pid)
        n0 = len(audit.read(0))
        (ca, _), (cp, _) = run_pair(acc, ["--json", "prune"], DELAYS[i], out)
        with reopen() as check:
            records = invariants(check, path)[n0:]
            assert (ca, cp) == (0, 0)  # prune takes no live apply and removes no open proposal
            assert (path.read_text(), state_of(check, pid)) == (POST, "applied")
            assert results(records) == ["attempted", "applied"]


def test_two_accepts_of_different_proposals_on_one_file(db: store.Store, rounds: Any) -> None:
    db.close()
    for i in range(ROUNDS):
        path, out = rounds(i)
        p1, p2 = f"sp-aaaaaaf{'abcde'[i]}", f"sp-aaaaaag{'abcde'[i]}"
        with reopen() as setup:
            ready(setup, path, p1)
            second(setup, path, p2)
        a1 = accept_argv(path, p1)
        a2 = accept_argv(path, p2, edit=True)
        n0 = len(audit.read(0))
        (c1, _), (c2, _) = run_pair(a1, a2, DELAYS[i], out)
        with reopen() as check:
            records = invariants(check, path)[n0:]
            content = path.read_text()
            assert sorted([c1, c2])[0] == 0 and sorted([c1, c2])[1] in LOSER_CODES, (c1, c2)
            winner, loser = (p1, p2) if c1 == 0 else (p2, p1)
            assert content == (POST if winner == p1 else POST2)  # one complete edit, no mix
            assert state_of(check, winner) == "applied"
            assert state_of(check, loser) in ("ready", "stale")
            assert results(records) == ["attempted", "applied"]  # exactly one writer
