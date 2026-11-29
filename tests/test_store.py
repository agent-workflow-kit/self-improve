from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from self_improve import gateway, statedir, store
from self_improve.errors import CliError


@pytest.fixture
def state_root(isolated_environment: Path) -> Path:
    return isolated_environment / ".local/state/self-improve"


@pytest.fixture
def db(state_root: Path) -> Iterator[store.Store]:
    with store.open_store() as s:
        yield s


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def reason(exc: pytest.ExceptionInfo[CliError]) -> str:
    return exc.value.details["reason"]


# --- state directory --------------------------------------------------------------------------


def test_fresh_start_creates_modes(db: store.Store, state_root: Path) -> None:
    assert mode(state_root) == 0o700
    for name in statedir.SUBDIRS:
        assert mode(state_root / name) == 0o700
    assert mode(state_root / "state.db") == 0o600


def test_wal_side_files_are_private(db: store.Store, state_root: Path) -> None:
    with db.write() as tx:
        tx.execute("INSERT INTO draft_slots (day, source, count) VALUES ('d', 's', 1)")
    for suffix in ("-wal", "-shm"):
        assert mode(state_root / f"state.db{suffix}") == 0o600


def test_restrictive_umask_still_gets_0700(state_root: Path) -> None:
    old = os.umask(0o077)
    try:
        statedir.ensure_state_dir()
    finally:
        os.umask(old)
    assert mode(state_root) == 0o700


def test_wrong_mode_is_refused_not_repaired(state_root: Path) -> None:
    state_root.mkdir(parents=True, mode=0o755)
    state_root.chmod(0o755)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert exc.value.exit_code == 20 and reason(exc) == "state_unsafe"
    assert mode(state_root) == 0o755
    assert not (state_root / "state.db").exists()


def test_symlinked_state_dir_is_refused(state_root: Path, tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    state_root.parent.mkdir(parents=True, exist_ok=True)
    state_root.symlink_to(real)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert reason(exc) == "state_unsafe"
    assert list(real.iterdir()) == []


def test_symlinked_subdir_is_refused(state_root: Path, tmp_path: Path) -> None:
    statedir.ensure_state_dir()
    (state_root / "locks").rmdir()
    (state_root / "locks").symlink_to(tmp_path)
    with pytest.raises(CliError) as exc:
        statedir.ensure_state_dir()
    assert reason(exc) == "state_unsafe"


def test_state_dir_that_is_a_file_is_refused(state_root: Path) -> None:
    state_root.parent.mkdir(parents=True, exist_ok=True)
    state_root.write_text("x")
    with pytest.raises(CliError) as exc:
        statedir.ensure_state_dir()
    assert reason(exc) == "state_unsafe"


def test_foreign_owner_is_refused(state_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    statedir.ensure_state_dir()
    monkeypatch.setattr(gateway, "current_uid", lambda: os.geteuid() + 1)
    with pytest.raises(CliError) as exc:
        statedir.ensure_state_dir()
    assert reason(exc) == "state_unsafe"


def test_db_file_checks(state_root: Path) -> None:
    with store.open_store():
        pass
    db_path = state_root / "state.db"
    db_path.chmod(0o644)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert reason(exc) == "state_unsafe"
    db_path.chmod(0o600)
    link = state_root / "second"
    os.link(db_path, link)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert reason(exc) == "state_unsafe"
    link.unlink()


def test_symlinked_db_is_refused(state_root: Path, tmp_path: Path) -> None:
    statedir.ensure_state_dir()
    target = tmp_path / "elsewhere.db"
    target.write_bytes(b"")
    target.chmod(0o600)
    (state_root / "state.db").symlink_to(target)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert reason(exc) == "state_unsafe"


def test_state_dir_ignores_xdg_and_home_env(
    isolated_environment: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    assert gateway.state_dir() == isolated_environment / ".local/state/self-improve"


def test_unwritable_home_maps_to_exit_12(
    isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(os, "mkdir", boom)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert exc.value.exit_code == 12 and reason(exc) == "store_unwritable"


# --- schema and migrations --------------------------------------------------------------------

TABLES = {
    "proposals", "runs", "applies", "draft_slots", "scanned_retros", "scan_state", "leases", "meta",
}  # fmt: skip


def test_schema_has_every_table(db: store.Store) -> None:
    names = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    assert db.version == store.latest_version()


def test_wal_and_pragmas(db: store.Store) -> None:
    assert db.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL


def _proposal(key: str, pid: str) -> tuple[str, ...]:
    return (pid, "r1", "c1", "{}", key, "ready", "2026-01-01T00:00:00.000000Z") * 1


def test_dedupe_index_is_plain_not_unique(db: store.Store) -> None:
    cols = "id, retro_id, candidate_id, candidate, dedupe_key, state, created_at, updated_at"
    with db.write() as tx:
        for pid in ("p1", "p2"):
            tx.execute(
                f"INSERT INTO proposals ({cols}) VALUES "
                "(?, 'r', 'c', '{}', 'k', 'ready', 't', 't')",
                (pid,),
            )
    assert db.conn.execute("SELECT count(*) FROM proposals WHERE dedupe_key='k'").fetchone()[0] == 2
    info = {r[1]: r[2] for r in db.conn.execute("PRAGMA index_list(proposals)")}
    assert info["proposals_dedupe"] == 0  # not unique


def test_reopen_is_idempotent(state_root: Path) -> None:
    with store.open_store() as s:
        with s.write() as tx:
            tx.execute("INSERT INTO draft_slots (day, source, count) VALUES ('d', 's', 3)")
    with store.open_store() as s:
        assert s.conn.execute("SELECT count FROM draft_slots").fetchone()[0] == 3
        assert s.conn.execute("SELECT value FROM meta").fetchone()[0] == "1"


def _v2(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE proposals ADD COLUMN extra TEXT")
    conn.execute("CREATE TABLE extras (id TEXT PRIMARY KEY)")


V2 = (*store.MIGRATIONS, store.Migration(2, "extra", _v2))


def test_migration_from_previous_schema_keeps_rows(state_root: Path) -> None:
    with store.open_store() as s:
        with s.write() as tx:
            tx.execute(
                "INSERT INTO proposals (id, retro_id, candidate_id, candidate, dedupe_key, state,"
                " created_at, updated_at) VALUES ('p1', 'r', 'c', '{}', 'k', 'ready', 't', 't')"
            )
    with store.open_store(migrations=V2) as s:
        assert s.version == 2
        row = s.conn.execute("SELECT id, state, extra FROM proposals").fetchone()
        assert tuple(row) == ("p1", "ready", None)
        s.conn.execute("SELECT * FROM extras")


def test_non_additive_migration_is_rolled_back(state_root: Path) -> None:
    def drop(conn: sqlite3.Connection) -> None:
        conn.execute("DROP TABLE draft_slots")

    with store.open_store():
        pass
    bad = (*store.MIGRATIONS, store.Migration(2, "drop", drop))
    with pytest.raises(RuntimeError, match="not additive"):
        store.open_store(migrations=bad)
    with store.open_store() as s:
        assert s.version == 1
        s.conn.execute("SELECT * FROM draft_slots")


def test_partial_migration_failure_rolls_back(state_root: Path) -> None:
    def half(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE half (id TEXT)")
        raise RuntimeError("crash")

    with store.open_store():
        pass
    with pytest.raises(RuntimeError):
        store.open_store(migrations=(*store.MIGRATIONS, store.Migration(2, "half", half)))
    with store.open_store() as s:
        names = {r[0] for r in s.conn.execute("SELECT name FROM sqlite_master")}
        assert "half" not in names and s.version == 1


def test_gappy_migrations_are_a_programmer_error(state_root: Path) -> None:
    with pytest.raises(ValueError):
        store.open_store(migrations=(store.Migration(2, "x", _v2),))


def test_future_schema_exits_20_store_newer(state_root: Path) -> None:
    with store.open_store(migrations=V2):
        pass
    with pytest.raises(CliError) as exc:
        store.open_store()  # the "old binary": latest version 1
    assert exc.value.exit_code == 20 and reason(exc) == "store_newer"


def test_future_schema_validate_still_opens_read_only(state_root: Path) -> None:
    with store.open_store(migrations=V2):
        pass
    with store.open_store(tolerate_newer=True) as s:
        assert s.newer and s.version == 2
        with pytest.raises(CliError) as exc:
            with s.write():
                pass
        assert reason(exc) == "store_newer"
        with pytest.raises(sqlite3.OperationalError):
            s.conn.execute("DELETE FROM meta")


def test_garbage_db_is_store_unwritable(state_root: Path) -> None:
    statedir.ensure_state_dir()
    p = state_root / "state.db"
    p.write_bytes(b"not a database" * 100)
    p.chmod(0o600)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert exc.value.exit_code == 12


def test_db_without_meta_is_not_silently_migrated(state_root: Path) -> None:
    statedir.ensure_state_dir()
    p = state_root / "state.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE other (x)")
    conn.commit()
    conn.close()
    p.chmod(0o600)
    with pytest.raises(CliError) as exc:
        store.open_store()
    assert exc.value.exit_code == 12


def test_write_rolls_back_on_error_and_does_not_nest(db: store.Store) -> None:
    with pytest.raises(KeyError):
        with db.write() as tx:
            tx.execute("INSERT INTO draft_slots (day, source, count) VALUES ('d', 's', 1)")
            raise KeyError("x")
    assert db.conn.execute("SELECT count(*) FROM draft_slots").fetchone()[0] == 0
    with db.write():
        with pytest.raises(RuntimeError):
            with db.write():
                pass


def test_sqlite_failure_in_write_maps_to_exit_12(db: store.Store) -> None:
    with pytest.raises(CliError) as exc:
        with db.write() as tx:
            tx.execute("INSERT INTO nonexistent VALUES (1)")
    assert exc.value.exit_code == 12 and reason(exc) == "store_unwritable"
    assert exc.value.details["retryable"] is True


# --- compare-and-set --------------------------------------------------------------------------


def add(db: store.Store, pid: str = "p1", state: str = "ready") -> None:
    with db.write() as tx:
        tx.execute(
            "INSERT INTO proposals (id, retro_id, candidate_id, candidate, dedupe_key, state,"
            " created_at, updated_at) VALUES (?, 'r', 'c', '{}', 'k', ?, 't', 't')",
            (pid, state),
        )


def test_cas_updates_when_state_matches(db: store.Store) -> None:
    add(db)
    with db.write() as tx:
        store.cas_proposal(tx, "p1", expected="ready", values={"state": "applied", "reason": None})
    assert db.conn.execute("SELECT state FROM proposals").fetchone()[0] == "applied"


def test_cas_zero_rows_is_not_ready_with_details(db: store.Store) -> None:
    add(db, state="applied")
    with pytest.raises(CliError) as exc:
        with db.write() as tx:
            store.cas_proposal(tx, "p1", expected="ready", values={"state": "rejected"})
    assert exc.value.exit_code == 20 and reason(exc) == "not_ready"
    assert exc.value.details["state"] == "applied" and exc.value.details["expected"] == "ready"
    assert db.conn.execute("SELECT state FROM proposals").fetchone()[0] == "applied"


def test_cas_accepts_several_expected_states(db: store.Store) -> None:
    add(db, state="failed")
    with db.write() as tx:
        store.cas_proposal(tx, "p1", expected=["ready", "failed"], values={"state": "rejected"})


def test_cas_missing_proposal_is_not_found(db: store.Store) -> None:
    with pytest.raises(CliError) as exc:
        with db.write() as tx:
            store.cas_proposal(tx, "nope", expected="ready", values={"state": "x"})
    assert exc.value.exit_code == 10


def test_cas_rejects_injection_shaped_column_names(db: store.Store) -> None:
    add(db)
    with pytest.raises(ValueError):
        with db.write() as tx:
            store.cas_proposal(
                tx,
                "p1",
                expected="ready",
                values={"state = 'x', id": "y"},  # noqa: B018
            )


def test_cas_values_are_bound_not_interpolated(db: store.Store) -> None:
    add(db)
    evil = "x'; DROP TABLE proposals; --"
    with db.write() as tx:
        store.cas_proposal(tx, "p1", expected="ready", values={"rationale": evil})
    assert db.conn.execute("SELECT rationale FROM proposals").fetchone()[0] == evil


def _applies(db: store.Store, pid: str = "p1") -> None:
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES ('at-1', ?, 'accept', '/t', 0, 't')",
            (pid,),
        )


def test_lease_free_write_blocked_by_applies_row(db: store.Store) -> None:
    add(db)
    _applies(db)
    with pytest.raises(CliError) as exc:
        with db.write() as tx:
            store.cas_proposal(
                tx, "p1", expected="ready", values={"state": "rejected"}, lease_free=True
            )
    assert reason(exc) == "already_running"
    assert db.conn.execute("SELECT state FROM proposals").fetchone()[0] == "ready"


def test_lease_free_write_blocked_by_live_lease_but_not_expired(
    db: store.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    add(db)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    with db.write() as tx:
        tx.execute(
            "INSERT INTO leases VALUES ('p1', 'tok', 1, 's', ?, ?)",
            (store.format_ts(base), store.format_ts(base + timedelta(seconds=120))),
        )
    with pytest.raises(CliError) as exc:
        with db.write() as tx:
            store.cas_proposal(
                tx, "p1", expected="ready", values={"state": "rejected"}, lease_free=True,
                now=base + timedelta(seconds=119),
            )  # fmt: skip
    assert reason(exc) == "already_running"
    with db.write() as tx:
        store.cas_proposal(
            tx, "p1", expected="ready", values={"state": "rejected"}, lease_free=True,
            now=base + timedelta(seconds=121),
        )  # fmt: skip


def test_lease_free_wrong_state_without_lease_is_not_ready(db: store.Store) -> None:
    add(db, state="applied")
    with pytest.raises(CliError) as exc:
        with db.write() as tx:
            store.cas_proposal(
                tx, "p1", expected="ready", values={"state": "rejected"}, lease_free=True
            )
    assert reason(exc) == "not_ready"


def test_lease_holder_write_ignores_own_lease_and_applies(db: store.Store) -> None:
    add(db)
    _applies(db)
    with db.write() as tx:
        store.cas_proposal(tx, "p1", expected="ready", values={"state": "applied"})


def test_cas_outside_transaction_is_a_programmer_error(db: store.Store) -> None:
    add(db)
    with pytest.raises(RuntimeError):
        store.cas_proposal(db.conn, "p1", expected="ready", values={"state": "x"})


def test_proposal_delete_blocked_by_applies_row(db: store.Store) -> None:
    add(db)
    _applies(db)
    with pytest.raises(CliError):
        with db.write() as tx:
            tx.execute("DELETE FROM proposals WHERE id = 'p1'")


def test_runs_cascade_with_proposal(db: store.Store) -> None:
    add(db)
    with db.write() as tx:
        tx.execute(
            "INSERT INTO runs (proposal_id, run_number, kind, state) "
            "VALUES ('p1', 1, 'draft', 'done')"
        )
        tx.execute("DELETE FROM proposals WHERE id = 'p1'")
    assert db.conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


# --- target locks -----------------------------------------------------------------------------


def test_target_lock_name_is_sha256_of_path() -> None:
    import hashlib

    assert statedir.target_lock_name("/a/b") == hashlib.sha256(b"/a/b").hexdigest() + ".lock"


def test_target_lock_excludes_second_taker_and_is_never_unlinked(state_root: Path) -> None:
    state = statedir.ensure_state_dir()
    with statedir.target_lock(state, "/x/y", timeout=1.0):
        with pytest.raises(CliError) as exc:
            with statedir.target_lock(state, "/x/y", timeout=0.2):
                pass
        assert reason(exc) == "already_running"
        with statedir.target_lock(state, "/other", timeout=0.2):
            pass
    lock = state.locks / statedir.target_lock_name("/x/y")
    assert lock.exists() and mode(lock) == 0o600
    with statedir.target_lock(state, "/x/y", timeout=0.2):
        pass
    assert lock.exists()


def test_target_lock_refuses_symlinked_lock_file(state_root: Path, tmp_path: Path) -> None:
    state = statedir.ensure_state_dir()
    (state.locks / statedir.target_lock_name("/z")).symlink_to(tmp_path / "victim")
    with pytest.raises(CliError):
        with statedir.target_lock(state, "/z", timeout=0.2):
            pass
    assert not (tmp_path / "victim").exists()
