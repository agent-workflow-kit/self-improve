"""``reject`` and ``prune`` through the CLI, against a real store and an injected clock."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, leases, log, proposals, store
from self_improve.cli import main

from . import schemacheck
from .fakes import FakeScript
from .golden import Golden
from .test_proposals import RETRO, SNAPSHOT, T0, Clock, clock, state_of  # noqa: F401
from .test_proposals import raw as _raw

DAY = 86400


@pytest.fixture
def db(isolated_environment: Path, clock: Clock) -> Iterator[store.Store]:  # noqa: F811
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    with store.open_store() as s:
        yield s


def raw(db: store.Store, pid: str, state: str, **kw: Any) -> None:
    _raw(db, pid, state, **kw)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET candidate = ? WHERE id = ?", (json.dumps(SNAPSHOT), pid))


def cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any, str]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    out = capsys.readouterr()
    text = out.out.strip()
    return code, (json.loads(text) if text else None), out.err


def log_lines() -> list[dict[str, Any]]:
    path = gateway.state_dir() / "log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def add_applies(db: store.Store, pid: str, attempt: str = "at-aaaaaaaaaaaaaaaaaaaaaaaaaa") -> None:
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES (?, ?, 'accept', '/t', 0, ?)",
            (attempt, pid, store.format_ts(T0)),
        )


def exists(db: store.Store, pid: str) -> bool:
    return db.conn.execute("SELECT 1 FROM proposals WHERE id = ?", (pid,)).fetchone() is not None


# --- reject -------------------------------------------------------------------------------------

ALLOWED = ("unresolved", "ready", "no_change", "failed", "stale")
NOT_READY = ("drafting", "refused", "applied", "undone")


@pytest.mark.parametrize("state", ALLOWED)
def test_reject_moves_allowed_states_to_rejected_user(
    db: store.Store, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    raw(db, "sp-aaaaaaaa", state, target="/t/x" if state != "unresolved" else None)
    code, doc, err = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 0, (doc, err)
    schemacheck.assert_valid(doc, "cli/reject.json")
    assert (doc["state"], doc["reason"]) == ("rejected", "user")
    assert doc["finished_at"] is not None
    assert state_of(db, "sp-aaaaaaaa") == "rejected"


@pytest.mark.parametrize("state", NOT_READY)
def test_reject_refuses_other_states_and_leaves_them(
    db: store.Store, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    raw(db, "sp-aaaaaaaa", state)
    if state == "drafting":
        leases.acquire(db, "sp-aaaaaaaa")  # without a live lease recovery would settle it first
    before = db.conn.execute("SELECT * FROM proposals").fetchall()
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 20
    details = doc["error"]["details"]
    assert details["reason"] == "not_ready" and details["state"] == state
    assert details["expected"] == list(ALLOWED)
    schemacheck.assert_valid(doc, "cli/error.json")
    assert db.conn.execute("SELECT * FROM proposals").fetchall() == before
    assert log_lines() == []


def test_reject_of_rejected_is_exit_10_with_state(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected")
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 10 and doc["error"]["details"]["state"] == "rejected"


def test_reject_unknown_and_prefix(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    raw(db, "sp-aaaabbbb", "ready")
    assert cli(capsys, "reject", "sp-cccc")[0] == 10
    assert cli(capsys, "reject", "sp-aaaa")[0] == 21
    assert cli(capsys, "reject", "sp-aaaab")[0] == 0
    assert state_of(db, "sp-aaaabbbb") == "rejected"
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_reject_live_lease_blocks(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    leases.acquire(db, "sp-aaaaaaaa")  # an edit run holds it
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_reject_drafting_with_live_lease_is_not_ready(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    leases.acquire(db, "sp-aaaaaaaa")
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 20 and doc["error"]["details"]["reason"] == "not_ready"


def test_reject_expired_lease_does_not_block(
    db: store.Store,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    leases.acquire(db, "sp-aaaaaaaa")
    clock.advance(1000)
    assert cli(capsys, "reject", "sp-aaaaaaaa")[0] == 0


def test_reject_applies_row_blocks(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    raw(db, "sp-aaaaaaaa", "stale")
    add_applies(db, "sp-aaaaaaaa")
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
    assert state_of(db, "sp-aaaaaaaa") == "stale"


def test_reject_dry_run(
    db: store.Store, capsys: pytest.CaptureFixture[str], golden: Golden
) -> None:
    raw(db, "sp-aaaaaaaa", "ready", target="/t/x")
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa", "--dry-run")
    assert code == 0
    schemacheck.assert_valid(doc, "cli/reject.json")
    golden.check_json("reject_dry_run.json", doc)
    assert state_of(db, "sp-aaaaaaaa") == "ready"
    assert log_lines() == []


@pytest.mark.parametrize("state", ("rejected", "drafting", "applied"))
def test_reject_dry_run_runs_the_same_checks(
    db: store.Store, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    raw(db, "sp-aaaaaaaa", state)
    assert cli(capsys, "reject", "sp-aaaaaaaa", "--dry-run")[0] == (
        10 if state == "rejected" else 20
    )


def test_reject_dry_run_sees_lease_and_applies(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    raw(db, "sp-bbbbbbbb", "ready")
    leases.acquire(db, "sp-aaaaaaaa")
    add_applies(db, "sp-bbbbbbbb")
    for pid in ("sp-aaaaaaaa", "sp-bbbbbbbb"):
        code, doc, err = cli(capsys, "reject", pid, "--dry-run")
        assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
        assert ("recovery_pending" in err) == (pid == "sp-bbbbbbbb")  # only a crashed apply


def test_reject_dry_run_creates_nothing(
    isolated_environment: Path,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa", "--dry-run")
    assert code == 10, doc
    assert not gateway.state_dir().exists()


def test_reject_logs_actor_and_decision_ids(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    code, _, _ = cli(
        capsys, "reject", "sp-aaaaaaaa", "--actor", "human:amy", "--decision-id", "d1",
        "--decision-id", "d2",
    )  # fmt: skip
    assert code == 0
    (record,) = log_lines()
    assert record["action"] == "proposal_state" and record["state"] == "rejected"
    assert record["reason"] == "user" and record["actor"] == "human:amy"
    assert record["decision_ids"] == ["d1", "d2"]
    schemacheck.assert_valid(record, "log.json")


def test_reject_default_actor_and_flag_gating(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    assert cli(capsys, "reject", "sp-aaaaaaaa", "--yes")[0] == 2
    assert state_of(db, "sp-aaaaaaaa") == "ready"
    assert cli(capsys, "reject", "sp-aaaaaaaa")[0] == 0
    assert log_lines()[0]["actor"] == "auto:unknown"


def test_reject_too_many_decision_ids_changes_nothing(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    ids = [x for i in range(17) for x in ("--decision-id", f"d{i}")]
    assert cli(capsys, "reject", "sp-aaaaaaaa", *ids)[0] == 2
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_reject_config_unsafe_refuses(
    db: store.Store, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir()
    cfg.chmod(0o770)
    code, doc, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code == 20 and doc["error"]["details"]["reason"] == "config_unsafe"
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_reject_tampered_state_fails_closed(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "bogus")
    code, _, _ = cli(capsys, "reject", "sp-aaaaaaaa")
    assert code != 0
    assert state_of(db, "sp-aaaaaaaa") == "bogus"


def test_reject_never_reads_the_retro(
    db: store.Store, fake_script: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    assert cli(capsys, "reject", "sp-aaaaaaaa")[0] == 0
    assert fake_script.calls("session-audit") == []


def test_reject_twice_second_is_already_in_state(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    assert cli(capsys, "reject", "sp-aaaaaaaa")[0] == 0
    assert cli(capsys, "reject", "sp-aaaaaaaa")[0] == 10


# --- prune --------------------------------------------------------------------------------------


def old(days: float) -> Any:
    return T0 - timedelta(days=days)


def test_prune_closed_states_by_finished_at(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    for state in ("refused", "rejected", "failed", "stale", "undone"):
        raw(db, f"sp-old{state[:4]}a"[:11].replace("old", "ol"), state, finished=old(91))
        raw(db, f"sp-new{state[:4]}a"[:11], state, finished=old(89))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0
    schemacheck.assert_valid(doc, "cli/prune.json")
    assert doc["removed"]["proposals"] == 5
    left = {r[0] for r in db.conn.execute("SELECT id FROM proposals")}
    assert all(p.startswith("sp-new") for p in left) and len(left) == 5


def test_prune_never_removes_open_or_drafting(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    for state in ("unresolved", "ready", "no_change", "drafting"):
        raw(db, f"sp-{state[:4]}aaaa", state, created=old(30), updated=old(30))
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 4


def test_prune_applied_uses_the_max_window(
    db: store.Store, capsys: pytest.CaptureFixture[str], isolated_environment: Path
) -> None:
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir()
    cfg.chmod(0o700)
    (cfg / "config.yaml").write_text("retention:\n  proposals: 10d\n  backups: 30d\n")
    (cfg / "config.yaml").chmod(0o600)
    raw(db, "sp-aaaaaaaa", "applied", applied_at=old(20))
    raw(db, "sp-bbbbbbbb", "applied", applied_at=old(31))
    raw(db, "sp-cccccccc", "rejected", finished=old(11))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["proposals"] == 2
    assert exists(db, "sp-aaaaaaaa") and not exists(db, "sp-bbbbbbbb")


def test_prune_expires_open_rows_then_keeps_them_for_the_window(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready", created=old(61), updated=old(61))
    raw(db, "sp-bbbbbbbb", "ready", created=old(59), updated=old(59))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["proposals"] == 0
    assert state_of(db, "sp-aaaaaaaa") == "rejected" and state_of(db, "sp-bbbbbbbb") == "ready"
    reason = db.conn.execute("SELECT reason FROM proposals WHERE id='sp-aaaaaaaa'").fetchone()[0]
    assert reason == "expired"
    kinds = [(r["action"], r.get("state"), r.get("reason")) for r in log_lines()]
    assert ("proposal_state", "rejected", "expired") in kinds and ("prune", None, None) in kinds


def test_prune_skips_live_lease_and_applies_row(
    db: store.Store,
    capsys: pytest.CaptureFixture[str],
    clock: Clock,  # noqa: F811
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    raw(db, "sp-bbbbbbbb", "stale", finished=old(200))
    raw(db, "sp-cccccccc", "ready", updated=old(200), created=old(200))
    raw(db, "sp-dddddddd", "rejected", finished=old(200))
    leases.acquire(db, "sp-aaaaaaaa")
    add_applies(db, "sp-bbbbbbbb")
    leases.acquire(db, "sp-cccccccc")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["proposals"] == 1
    assert exists(db, "sp-aaaaaaaa") and exists(db, "sp-bbbbbbbb") and exists(db, "sp-cccccccc")
    assert state_of(db, "sp-cccccccc") == "ready"
    assert not exists(db, "sp-dddddddd")
    clock.advance(1000)  # the lease expired: now removable
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == 1
    assert not exists(db, "sp-aaaaaaaa")
    assert (
        db.conn.execute("SELECT COUNT(*) FROM leases WHERE object_id='sp-aaaaaaaa'").fetchone()[0]
        == 0
    )


def test_prune_dry_run_counts_and_writes_nothing(
    db: store.Store, capsys: pytest.CaptureFixture[str], golden: Golden
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    raw(db, "sp-bbbbbbbb", "ready", created=old(100), updated=old(100))
    code, doc, _ = cli(capsys, "prune", "--dry-run")
    assert code == 0 and doc["dry_run"] is True
    schemacheck.assert_valid(doc, "cli/prune.json")
    golden.check_json("prune_dry_run.json", doc)
    assert exists(db, "sp-aaaaaaaa") and state_of(db, "sp-bbbbbbbb") == "ready"
    assert log_lines() == []


def test_prune_without_state_dir_dry_run_creates_nothing(
    isolated_environment: Path,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    code, doc, _ = cli(capsys, "prune", "--dry-run")
    assert code == 0 and doc["removed"]["proposals"] == 0
    assert not gateway.state_dir().exists()


def test_prune_golden_output(
    db: store.Store, capsys: pytest.CaptureFixture[str], golden: Golden
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0
    golden.check_json("prune_run.json", doc)


def test_prune_second_caller_exits_0_already_running(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    leases.acquire(db, "prune")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["warnings"] == ["already_running"]
    schemacheck.assert_valid(doc, "cli/prune.json")
    assert exists(db, "sp-aaaaaaaa") and log_lines() == []
    capsys.readouterr()
    assert main(["prune"]) == 0
    assert "already running" in capsys.readouterr().out


def test_prune_releases_its_lease(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli(capsys, "prune")[0] == 0
    assert not leases.is_live(db, "prune")
    assert cli(capsys, "prune")[1]["warnings"] == []


def test_prune_slots_older_than_two_days(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    with db.write() as tx:
        for day in ("2026-05-28", "2026-05-29", "2026-05-30", "2026-06-01"):
            tx.execute("INSERT INTO draft_slots VALUES (?, 'manual', 1)", (day,))
    assert cli(capsys, "prune")[0] == 0
    days = [r[0] for r in db.conn.execute("SELECT day FROM draft_slots ORDER BY day")]
    assert days == ["2026-05-30", "2026-06-01"]


def test_prune_tampered_rows_are_kept(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    raw(db, "sp-aaaaaaaa", "bogus", finished=old(500))
    raw(db, "sp-bbbbbbbb", "rejected")  # closed without finished_at
    assert cli(capsys, "prune")[0] == 0
    assert exists(db, "sp-aaaaaaaa") and exists(db, "sp-bbbbbbbb")


def test_prune_matches_removable_ids(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    for i, state in enumerate(("refused", "rejected", "failed", "stale", "undone")):
        raw(db, f"sp-aaaaaaa{'abcde'[i]}", state, finished=old(50 + 20 * i))
    raw(db, "sp-bbbbbbba", "applied", applied_at=old(95))
    want = proposals.removable_ids(db, proposals_seconds=90 * DAY, backups_seconds=90 * DAY)
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == len(want) == 3


def test_prune_deletes_runs_with_the_row_and_is_one_transaction(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for pid in ("sp-aaaaaaaa", "sp-bbbbbbbb"):
        raw(db, pid, "rejected", finished=old(200))
        with db.write() as tx:
            tx.execute(
                "INSERT INTO runs (proposal_id, run_number, kind, state)"
                " VALUES (?, 1, 'draft', 'done')",
                (pid,),
            )
    real = leases.is_live_in
    calls = {"n": 0}

    def boom(conn: Any, object_id: str, now: Any) -> bool:
        if object_id.startswith("sp-"):
            calls["n"] += 1
            if calls["n"] == 3:  # second row inside the delete transaction
                raise RuntimeError("crash")
        return real(conn, object_id, now)

    monkeypatch.setattr(leases, "is_live_in", boom)
    assert cli(capsys, "prune")[0] == 1  # internal
    assert exists(db, "sp-aaaaaaaa") and exists(db, "sp-bbbbbbbb")
    assert db.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
    monkeypatch.setattr(leases, "is_live_in", real)
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == 2
    assert db.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_prune_row_changed_after_the_scan_is_kept(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    raw(db, "sp-bbbbbbbb", "rejected", finished=old(200))
    real = proposals.removable_ids

    def scan_then_race(*a: Any, **kw: Any) -> list[str]:
        ids = real(*a, **kw)
        add_applies(db, "sp-aaaaaaaa")  # an apply starts after the scan
        with db.write() as tx:  # and another row was just closed again
            tx.execute(
                "UPDATE proposals SET finished_at = ? WHERE id = 'sp-bbbbbbbb'",
                (store.format_ts(T0),),
            )
        return ids

    monkeypatch.setattr(proposals, "removable_ids", scan_then_race)
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == 0
    assert exists(db, "sp-aaaaaaaa") and exists(db, "sp-bbbbbbbb")


def snapshot(root: Path, skip: tuple[str, ...]) -> dict[str, tuple[Any, ...]]:
    """(kind, inode, size, content hash or link target) of every path under ``root``."""
    seen: dict[str, tuple[Any, ...]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(skip):
            continue
        st = path.lstat()
        if path.is_symlink():
            seen[rel] = ("link", st.st_ino, st.st_size, os.readlink(path))
        elif path.is_dir():
            seen[rel] = ("dir", st.st_ino, 0, None)
        else:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            seen[rel] = ("file", st.st_ino, st.st_size, digest)
    return seen


def test_prune_never_touches_files_in_or_outside_the_state_dir(
    db: store.Store, capsys: pytest.CaptureFixture[str], isolated_environment: Path
) -> None:
    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    raw(db, "sp-bbbbbbbb", "stale", finished=old(200))
    state = gateway.state_dir()
    outside = isolated_environment / "user-file"
    outside.write_text("keep")
    for sub in ("locks", "backups/not-a-proposal", "tmp"):  # (#35: id-named folders are pruned)
        (state / sub).mkdir(parents=True, exist_ok=True)
    (state / "locks" / ("a" * 64 + ".lock")).write_text("")
    (state / "locks" / "log.jsonl.lock").write_text("")  # the log append's own lock
    (state / "locks" / "log.jsonl.lock").chmod(0o600)
    (state / "backups" / "not-a-proposal" / "pre").write_text("pre-image")
    (state / "tmp" / "stale.tmp").write_text("temp")
    (state / "tmp" / ".si-orphan-123-abc").write_text("orphan")
    (state / "tmp" / "link").symlink_to(outside)
    assert log.prune(proposals=7, backups=0, session_artifacts=0, sessions=0, temp_files=0,
                     actor=None)  # fmt: skip
    (state / "audit.jsonl").write_text('{"x":1}\n')
    skip = ("state.db", "log.jsonl")
    before = snapshot(state, skip)
    log_before = (state / "log.jsonl").read_bytes()
    outside_before = snapshot(isolated_environment, ("state", ".local", ".config"))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["proposals"] == 2
    assert snapshot(state, skip) == before
    grown = (state / "log.jsonl").read_bytes()
    assert grown.startswith(log_before)
    (line,) = grown[len(log_before) :].decode().splitlines()
    assert json.loads(line)["action"] == "prune"
    assert snapshot(isolated_environment, ("state", ".local", ".config")) == outside_before
    assert outside.read_text() == "keep"


def test_prune_flags(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli(capsys, "prune", "--yes")[0] == 2
    assert cli(capsys, "prune", "--actor", "auto:self-improve-cron")[0] == 0
    assert [r for r in log_lines() if r["action"] == "prune"][0][
        "actor"
    ] == "auto:self-improve-cron"


def test_prune_log_failure_does_not_fail_the_command(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(log, "prune", lambda **_: False)
    code, doc, err = cli(capsys, "prune")
    assert code == 0 and "log record" in err


GARBAGE = ("", "0", "1", "2000", "-1", "2026", "0000-00-00", " ", "0000-00-00T00:00:00.000000Z")


def set_column(db: store.Store, pid: str, column: str, value: str | None) -> None:
    with db.write() as tx:
        tx.execute(f"UPDATE proposals SET {column} = ? WHERE id = ?", (value, pid))


@pytest.mark.parametrize("garbage", GARBAGE)
@pytest.mark.parametrize(
    ("state", "column"), [("rejected", "finished_at"), ("applied", "applied_at")]
)
def test_prune_keeps_rows_with_a_garbage_timestamp(
    db: store.Store, capsys: pytest.CaptureFixture[str], state: str, column: str, garbage: str
) -> None:
    raw(db, "sp-aaaaaaaa", state, finished=old(200), applied_at=old(200))
    set_column(db, "sp-aaaaaaaa", column, garbage)
    assert proposals.removable_ids(db, proposals_seconds=90 * DAY, backups_seconds=90 * DAY) == []
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["proposals"] == 0
    assert exists(db, "sp-aaaaaaaa")


@pytest.mark.parametrize("garbage", GARBAGE)
def test_prune_never_expires_an_open_row_with_a_garbage_updated_at(
    db: store.Store, capsys: pytest.CaptureFixture[str], garbage: str
) -> None:
    raw(db, "sp-aaaaaaaa", "ready", created=old(200), updated=old(200))
    set_column(db, "sp-aaaaaaaa", "updated_at", garbage)
    assert cli(capsys, "prune")[0] == 0
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_prune_keeps_null_timestamps(db: store.Store, capsys: pytest.CaptureFixture[str]) -> None:
    raw(db, "sp-aaaaaaaa", "rejected")
    raw(db, "sp-bbbbbbbb", "applied")
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == 0
    assert exists(db, "sp-aaaaaaaa") and exists(db, "sp-bbbbbbbb")


MICRO = timedelta(microseconds=1)


@pytest.mark.parametrize("state", ("rejected", "applied"))
def test_prune_boundary_exactly_at_the_cutoff_is_kept(
    db: store.Store, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    raw(db, "sp-aaaaaaaa", state, finished=old(90), applied_at=old(90))
    raw(db, "sp-bbbbbbbb", state, finished=old(90) - MICRO, applied_at=old(90) - MICRO)
    assert cli(capsys, "prune")[1]["removed"]["proposals"] == 1
    assert exists(db, "sp-aaaaaaaa") and not exists(db, "sp-bbbbbbbb")


def test_prune_boundary_of_the_open_expiry(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready", created=old(60), updated=old(60))
    raw(db, "sp-bbbbbbbb", "ready", created=old(60) - MICRO, updated=old(60) - MICRO)
    assert cli(capsys, "prune")[0] == 0
    assert state_of(db, "sp-aaaaaaaa") == "ready" and state_of(db, "sp-bbbbbbbb") == "rejected"


ALL_STATES = (
    "unresolved", "drafting", "ready", "no_change", "refused", "rejected", "failed", "stale",
    "undone", "applied",
)  # fmt: skip
EDGES = ("null", "garbage", "old91", "old90", "old89")


def test_prune_deletes_exactly_the_removable_ids_and_dry_run_counts_them(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    n = 0
    for state in ALL_STATES:
        for edge in EDGES:
            for extra in ("none", "lease", "applies"):
                pid = f"sp-{alphabet[n // 32]}{alphabet[n % 32]}aaaaaa"
                n += 1
                when = {"old91": old(91), "old90": old(90), "old89": old(89)}.get(edge)
                closed = state in proposals.CLOSED_STATES
                raw(db, pid, state, created=old(200), updated=old(200),
                    finished=when if closed else None,
                    applied_at=when if state == "applied" else None,
                    target=None if state == "unresolved" else "/t/x")  # fmt: skip
                if edge == "garbage" and closed:
                    set_column(db, pid, "finished_at", "2000")
                if edge == "garbage" and state == "applied":
                    set_column(db, pid, "applied_at", "2000")
                if extra == "lease":
                    leases.acquire(db, pid)
                elif extra == "applies":
                    add_applies(db, pid, f"at-{n:026d}")
    before = {r[0] for r in db.conn.execute("SELECT id FROM proposals")}
    want = set(proposals.removable_ids(db, proposals_seconds=90 * DAY, backups_seconds=90 * DAY))
    assert want  # the table has removable rows
    dry = cli(capsys, "prune", "--dry-run")[1]
    assert dry["removed"]["proposals"] == len(want)
    real = cli(capsys, "prune")[1]
    after = {r[0] for r in db.conn.execute("SELECT id FROM proposals")}
    assert before - after == want
    assert real["removed"]["proposals"] == len(want)


@pytest.mark.parametrize("phase", ("acquire", "expire", "delete", "slots"))
def test_prune_stops_when_its_lease_is_taken_over_between_phases(
    db: store.Store,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    from self_improve import retention

    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    raw(db, "sp-bbbbbbbb", "ready", created=old(200), updated=old(200))
    with db.write() as tx:
        tx.execute("INSERT INTO draft_slots VALUES ('2026-05-01', 'manual', 1)")

    def steal() -> None:
        with db.write() as tx:
            tx.execute("UPDATE leases SET token = 'thief' WHERE object_id = 'prune'")

    def after(owner: Any, name: str) -> None:
        real = getattr(owner, name)

        def wrapped(*a: Any, **kw: Any) -> Any:
            result = real(*a, **kw)
            steal()
            return result

        monkeypatch.setattr(owner, name, wrapped)

    after(
        {
            "acquire": leases,
            "expire": proposals,
            "delete": retention,
            "slots": retention,
        }[phase],
        {
            "acquire": "acquire",
            "expire": "expire_open",
            "delete": "_delete_removable",
            "slots": "_prune_slots",
        }[phase],
    )
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert [r for r in log_lines() if r["action"] == "prune"] == []
    assert [r for r in log_lines() if r["action"] == "proposal_state"] == []
    # the thief's lease is untouched by the loser's release
    row = db.conn.execute("SELECT token FROM leases WHERE object_id = 'prune'").fetchone()
    assert row[0] == "thief"
    slots = db.conn.execute("SELECT COUNT(*) FROM draft_slots").fetchone()[0]
    assert (exists(db, "sp-aaaaaaaa"), slots) == {
        "acquire": (True, 1),
        "expire": (True, 1),
        "delete": (False, 1),
        "slots": (False, 0),
    }[phase]
    assert state_of(db, "sp-bbbbbbbb") == ("ready" if phase == "acquire" else "rejected")


def test_prune_text_shows_counts_when_the_lease_is_lost_after_the_delete(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from self_improve import retention

    raw(db, "sp-aaaaaaaa", "rejected", finished=old(200))
    real = retention._delete_removable

    def delete_then_steal(*a: Any, **kw: Any) -> Any:
        result = real(*a, **kw)
        with db.write() as tx:
            tx.execute("UPDATE leases SET token = 'thief' WHERE object_id = 'prune'")
        return result

    monkeypatch.setattr(retention, "_delete_removable", delete_then_steal)
    capsys.readouterr()
    assert main(["prune"]) == 0
    out = capsys.readouterr().out
    assert "removed: 1 proposals" in out
    assert not exists(db, "sp-aaaaaaaa")


def test_prune_renews_its_lease_between_phases(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = leases.renew

    def spy(s: Any, lease: Any) -> Any:
        calls.append(lease.object_id)
        return real(s, lease)

    monkeypatch.setattr(leases, "renew", spy)
    assert cli(capsys, "prune")[0] == 0
    # expiry, after recovery, delete, slot and pre-image removal, leftover files, log
    assert calls == ["prune"] * 6


def test_reject_decision_id_cap_wins_over_unsafe_config(
    db: store.Store, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir()
    cfg.chmod(0o770)
    ids = [x for i in range(17) for x in ("--decision-id", f"d{i}")]
    assert cli(capsys, "reject", "sp-aaaaaaaa", *ids)[0] == 2
    assert cli(capsys, "prune", *ids)[0] == 2
    assert cli(capsys, "prune")[0] == 20  # the unsafe config still refuses on its own


# --- real processes (run with -m process) -----------------------------------------------------

CHILD = textwrap.dedent(
    """
    import sys
    from self_improve import gateway
    from self_improve.cli import main
    home = sys.argv[1]
    gateway.home_dir = lambda: home
    gateway.user_name = lambda: "tester"
    sys.exit(main(sys.argv[2:]))
    """
)


def child(home: Path, *argv: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, str(home), *argv, "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip


@pytest.mark.process
def test_three_concurrent_rejects_one_wins(db: store.Store, isolated_environment: Path) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    procs = [child(isolated_environment, "reject", "sp-aaaaaaaa") for _ in range(3)]
    codes = sorted(p.wait(timeout=120) for p in procs)
    for p in procs:
        for stream in (p.stdout, p.stderr):
            assert stream is not None
            stream.close()
    assert codes == [0, 10, 10]
    assert len(log_lines()) == 1


@pytest.mark.process
def test_concurrent_prunes_never_double_count(
    db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(30):
        raw(db, f"sp-aaaaaa{'abcdefghijklmnopqrstuvwxyz234567'[i]}a", "rejected", finished=old(200))
    # The children run on the real clock, so the parent takes the lease on it too.
    monkeypatch.setattr(gateway, "now", lambda: datetime.now(UTC))
    held = leases.acquire(db, "prune")
    docs = []
    blocked = [child(isolated_environment, "prune") for _ in range(3)]  # overlap is certain
    for p in blocked:
        out, _ = p.communicate(timeout=120)
        assert p.returncode == 0
        docs.append(json.loads(out))
    assert [d["warnings"] for d in docs] == [["already_running"]] * 3
    assert db.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 30
    assert leases.release(db, held)
    racing = [child(isolated_environment, "prune") for _ in range(3)]
    for p in racing:
        out, _ = p.communicate(timeout=120)
        assert p.returncode == 0
        docs.append(json.loads(out))
    assert any(d["warnings"] == ["already_running"] for d in docs)
    assert sum(d["removed"]["proposals"] for d in docs) == 30
    assert db.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0


_ = (os, stat)


@pytest.mark.parametrize(("command", "state"), [("accept", "ready"), ("undo", "applied"),
                                                ("reject", "ready")])  # fmt: skip
@pytest.mark.parametrize("quiet", [False, True])
def test_every_dry_run_that_finds_an_applies_row_says_recovery_pending(
    db: store.Store, capsys: pytest.CaptureFixture[str], command: str, state: str, quiet: bool
) -> None:
    raw(db, "sp-bbbbbbbb", state)
    add_applies(db, "sp-bbbbbbbb")
    extra = ["--quiet"] if quiet else []
    code, doc, err = cli(capsys, command, "sp-bbbbbbbb", "--dry-run", *extra)
    assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
    assert "recovery_pending" in err  # --quiet does not silence it: the envelope has no slot


@pytest.mark.parametrize(("command", "state"), [("accept", "ready"), ("undo", "applied")])
def test_a_dry_run_blocked_by_a_lease_alone_prints_no_recovery_warning(
    db: store.Store, capsys: pytest.CaptureFixture[str], command: str, state: str
) -> None:
    raw(db, "sp-aaaaaaaa", state)
    leases.acquire(db, "sp-aaaaaaaa")
    code, _doc, err = cli(capsys, command, "sp-aaaaaaaa", "--dry-run")
    assert code == 20 and "recovery_pending" not in err


# --- no hook for a rejection (issue #40) ------------------------------------------------------


def _hooks_must_not_run(monkeypatch: pytest.MonkeyPatch, home: Path) -> list[str]:
    """Every hook configured, the runner replaced by one that records and fails the test."""
    from self_improve import hooks

    from .test_propose import write_config

    names = ("pre-draft", "pre-accept", "post-accept", "post-attention")
    write_config(home, "hooks:\n" + "".join(f"  {n}:\n    - cmd: 'exit 0'\n" for n in names))
    ran: list[str] = []

    def spy(spec: Any, **_k: Any) -> Any:
        ran.append(str(spec["cmd"]))
        raise AssertionError("a hook ran for a rejection")

    monkeypatch.setattr(hooks, "_run_one", spy)
    return ran


def test_reject_fires_no_hook(
    db: store.Store,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    isolated_environment: Path,
) -> None:
    """``rejected`` is not an attention state: only ``ready`` and ``failed`` are."""
    ran = _hooks_must_not_run(monkeypatch, isolated_environment)
    raw(db, "sp-aaaaaaaa", "ready", target="/t/x")
    assert cli(capsys, "reject", "sp-aaaaaaaa")[0] == 0 and ran == []


def test_the_prune_expiry_fires_no_hook(
    db: store.Store,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    isolated_environment: Path,
) -> None:
    ran = _hooks_must_not_run(monkeypatch, isolated_environment)
    raw(db, "sp-aaaaaaaa", "ready", created=old(61), updated=old(61))
    assert cli(capsys, "prune")[0] == 0 and ran == []
    assert state_of(db, "sp-aaaaaaaa") == "rejected"
