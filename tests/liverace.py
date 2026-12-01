"""The live apply race scenarios (issue #42), shared by the live module and its rehearsal.

``tests/test_live_race.py`` (marker ``live``, gated by the opt-in, spends nothing) and
``tests/test_live_race_rehearsal.py`` (marker ``process``, runs without any opt-in) call the same
functions, so the code the human runs was exercised before. Real files, a real separate writer
process (``tests/racewriter.py``), the real ``renameat2`` and ``flock``; only the moment the writer
acts is controlled. Every file lives under the test's private home. A few racers, no load.
"""

from __future__ import annotations

import errno
import os
import select
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

import pytest

from self_improve import cli, gateway, store

from .raceutil import accept_argv
from .test_accept import POST, PRE, ready, row

WRITER = Path(__file__).with_name("racewriter.py")
ROUND_DELAYS = (0.0, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1)
"""Seconds the writer waits after the start signal: sweeps the writer across the accept's run."""
ROUND_IDS = tuple(f"sp-{ch * 8}" for ch in "cdefghi")
ANSWER_WAIT = 30.0
THEIRS = "their save (a rename-style writer)\n"
FD_TEXT = "saved through the old descriptor\n"


class Writer:
    """One writer process. Its PID is recorded; ``close`` ends exactly that process."""

    def __init__(self, mode: str, target: Path, text: str) -> None:
        self.proc = subprocess.Popen(  # noqa: S603 - the interpreter running this repo's script
            [sys.executable, "-I", str(WRITER), mode, str(target), text],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.pid = self.proc.pid
        try:
            answer = self.read()
            if answer != "ready":
                raise AssertionError(f"writer {self.pid} answered {answer!r}, not 'ready'")
        except BaseException:
            self.close()  # a child that never became ready is reaped: exactly our own handle
            raise

    def read(self) -> str:
        out: IO[str] | None = self.proc.stdout
        assert out is not None
        ready_to_read, _, _ = select.select([out], [], [], ANSWER_WAIT)
        if not ready_to_read:
            raise AssertionError(f"writer {self.pid} gave no answer in {ANSWER_WAIT}s")
        return out.readline().strip()

    def tell(self, line: str) -> None:
        stdin: IO[str] | None = self.proc.stdin
        assert stdin is not None
        stdin.write(line + "\n")
        stdin.flush()

    def ask(self, line: str) -> str:
        self.tell(line)
        return self.read()

    def close(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout):
            if stream is not None:
                stream.close()
        if self.proc.poll() is None:
            self.proc.kill()  # exactly this child
        self.proc.wait(timeout=10)


MOUNTS = "/proc/mounts"


def fs_type(path: Path, mounts: str = MOUNTS) -> str:
    """The filesystem type of ``path`` from the mount table (the longest mount point that holds
    it; of several mounts on one mount point the last listed, the top one, wins), or ``unknown``
    where that file does not exist."""
    real = os.path.realpath(path)
    best, kind = "", "unknown"
    try:
        with open(mounts, encoding="utf-8", errors="replace") as handle:
            for entry in handle:
                fields = entry.split()
                if len(fields) < 3:
                    continue
                point = fields[1].replace("\\040", " ")
                inside = real == point or real.startswith(point.rstrip("/") + "/")
                if inside and len(point) >= len(best):
                    best, kind = point, fields[2]
    except OSError:
        return "unknown"
    return kind


class ExchangeWatch:
    """``gateway.rename_exchange_at`` with a record of what happened to it: how many exchanges
    really ran and whether the filesystem refused one (``UNSUPPORTED_EXCHANGE_ERRNOS``). The
    strict race assertions key on this, not on the platform (``exchange_supported``): a filesystem
    can refuse the exchange at run time, and the apply then takes the weaker replace."""

    def __init__(
        self, real: Callable[[int, str, str], None], before: Callable[[], None] | None = None
    ) -> None:
        self.real = real
        self.before = before
        self.performed = 0
        self.errno: int | None = None

    def __call__(self, dir_fd: int, first: str, second: str) -> None:
        if self.before is not None:
            self.before()
        try:
            self.real(dir_fd, first, second)
        except OSError as exc:
            self.errno = exc.errno
            raise
        self.performed += 1

    @property
    def refused(self) -> bool:
        return self.errno in gateway.UNSUPPORTED_EXCHANGE_ERRNOS

    @property
    def errno_name(self) -> str:
        return errno.errorcode.get(self.errno or 0, str(self.errno))


def leftovers(directory: Path) -> list[str]:
    return sorted(n for n in os.listdir(directory) if n.startswith((".si-", ".writer-")))


def applies(db: store.Store) -> int:
    return int(db.conn.execute("SELECT COUNT(*) FROM applies").fetchone()[0])


def clean_after(db: store.Store, path: Path) -> list[str]:
    """What a finished apply must not leave behind: a temporary file, an intent row."""
    problems = [f"leftover file {n}" for n in leftovers(path.parent)]
    if applies(db):
        problems.append("an intent row is left")
    return problems


def injected_rename(
    db: store.Store, path: Path, monkeypatch: pytest.MonkeyPatch, pid: str = "sp-aaaaaaaa"
) -> dict[str, Any]:
    """The writer's rename lands after the apply's verify and before its exchange (the exact
    window the post-check exists for): the apply must exit 20 and their file must stay."""
    ready(db, path, pid)
    writer: Writer | None = None
    answers: list[str] = []

    def before_exchange() -> None:
        if writer is not None and not answers:
            answers.append(writer.ask("go 0"))

    watch = ExchangeWatch(gateway.rename_exchange_at, before_exchange)
    monkeypatch.setattr(gateway, "rename_exchange_at", watch)
    try:
        writer = Writer("rename", path, THEIRS)
        code = cli.main(accept_argv(path, pid))
    finally:
        monkeypatch.setattr(gateway, "rename_exchange_at", watch.real)
        if writer is not None:
            writer.close()
    facts: dict[str, Any] = {
        "exit": code,
        "state": row(db, pid)["state"],
        "target_is_theirs": path.read_text() == THEIRS,
        "exchange_supported": gateway.exchange_supported(),
        "performed": watch.performed > 0,
        "attempted": watch.performed > 0 or watch.errno is not None,
        "fallback": watch.refused or not gateway.exchange_supported(),
        "writer_answers": answers,
        "exchange_errno": watch.errno,
        "fs": fs_type(path),
        "problems": clean_after(db, path),
    }
    if not answers:
        facts["window"] = "not reached: this platform has no exchange (the weaker fallback ran)"
        return facts
    if watch.refused:
        # The platform has renameat2 but this filesystem refused the exchange: the apply took the
        # weaker replace, so there is no window to catch and no stale exit to assert. Only the
        # cleanliness checks (no temporary file, no intent row) hold.
        facts["window"] = f"not reached (filesystem refused exchange: {watch.errno_name})"
        return facts
    if not watch.performed:
        facts["problems"].append(f"the exchange failed with {watch.errno_name}, not performed")
        return facts
    if code != 20:
        facts["problems"].append(f"exit {code}, want 20 (the writer's rename must make it stale)")
    if not facts["target_is_theirs"]:
        facts["problems"].append("their save is not on the target: a lost update")
    if facts["state"] != "stale":
        facts["problems"].append(f"state {facts['state']!r}, want 'stale'")
    return facts


def free_round(
    index: int,
    delay: float,
    db: store.Store,
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """One accept against a writer that starts ``delay`` seconds after the same signal. Whatever
    the interleaving: exit 0 or 20, no leftover, and (where the exchange works) their save is
    never lost."""
    path = directory / f"round{index}" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(PRE)
    path.chmod(0o644)
    pid = ROUND_IDS[index]
    ready(db, path, pid)
    theirs = f"their save {index}\n"
    writer: Writer | None = None
    watch = ExchangeWatch(gateway.rename_exchange_at)
    monkeypatch.setattr(gateway, "rename_exchange_at", watch)
    try:
        writer = Writer("rename", path, theirs)
        writer.tell(f"go {delay}")
        code = cli.main(accept_argv(path, pid))
        answer = writer.read()
    finally:
        monkeypatch.setattr(gateway, "rename_exchange_at", watch.real)
        if writer is not None:
            writer.close()
    final = path.read_text()
    problems = clean_after(db, path)
    if code not in (0, 20):
        problems.append(f"exit {code}, want 0 or 20")
    if answer != "done":
        problems.append(f"writer answered {answer!r}")
    if watch.performed and final != theirs:  # only where an exchange really ran
        problems.append("their save is not on the target: a lost update")
    if final not in (theirs, POST):
        problems.append("the target is neither version: a mix")
    return {
        "round": index,
        "delay_s": delay,
        "performed": watch.performed > 0,
        "attempted": watch.performed > 0 or watch.errno is not None,
        "fallback": watch.refused or not gateway.exchange_supported(),
        "exchange_errno": watch.errno,
        "exit": code,
        "state": row(db, pid)["state"],
        "final": "theirs" if final == theirs else "applied" if final == POST else "other",
        "problems": problems,
    }


def open_descriptor(db: store.Store, path: Path, pid: str = "sp-aaaaaaaa") -> dict[str, Any]:
    """A writer holds an open descriptor to the old file while the apply runs (it changes
    nothing, so the apply succeeds); its later save goes to the swapped-out, unlinked file and is
    lost: the documented residual of the exchange (interface.md, Residual risks)."""
    ready(db, path, pid)
    writer: Writer | None = None
    try:
        writer = Writer("fd", path, FD_TEXT)
        code = cli.main(accept_argv(path, pid))
        answer = writer.ask("save")
    finally:
        if writer is not None:
            writer.close()
    final = path.read_text()
    problems = clean_after(db, path)
    if code != 0:
        problems.append(f"exit {code}, want 0 (an idle open descriptor changes nothing)")
    if answer != "done":
        problems.append(f"writer answered {answer!r}")
    if final != POST:
        problems.append("the target is not the applied text")
    return {
        "exit": code,
        "state": row(db, pid)["state"],
        "target_is_applied": final == POST,
        "writer_save_lost": FD_TEXT not in final,
        "fs": fs_type(path),
        "problems": problems,
    }


def run_free_rounds(
    db: store.Store,
    directory: Path,
    log: Callable[[dict[str, Any]], None],
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, Any]]:
    results = []
    for index, delay in enumerate(ROUND_DELAYS):
        result = free_round(index, delay, db, directory, monkeypatch)
        log(result)
        results.append(result)
    return results
