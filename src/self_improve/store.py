"""The SQLite store (``state.db``): open, migrate additively, transact, compare-and-set.

Extension point for later issues: append one ``Migration`` to ``MIGRATIONS`` (next version
number, additive statements only: new tables, new columns with a default or nullable, new
indexes) and never edit an earlier one. ``migrate`` rejects a migration that drops or renames
a table or column. Do not add columns to the version 1 statements below.

Concurrency: WAL, ``synchronous=FULL``, a busy timeout, and every write inside
``Store.write()``, which is ``BEGIN IMMEDIATE`` so the write lock is taken up front and a
read-then-write sequence cannot interleave with another writer. A database written by a newer
version is refused (``store_newer``) before anything is changed.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from . import gateway, statedir
from .errors import CliError

BUSY_TIMEOUT_MS = 5000
DB_NAME = "state.db"
VERSION_KEY = "schema_version"
TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
"""Fixed-width UTC text, so string order is time order (used in SQL comparisons)."""


def format_ts(moment: datetime) -> str:
    """UTC text for a timezone-aware ``datetime`` (naive input is a programmer error)."""
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    from datetime import UTC

    return moment.astimezone(UTC).strftime(TS_FORMAT)


def parse_ts(text: str) -> datetime:
    from datetime import UTC

    return datetime.strptime(text, TS_FORMAT).replace(tzinfo=UTC)


# --- Migrations -------------------------------------------------------------------------------


class Migration(NamedTuple):
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]
    """Runs inside ``BEGIN IMMEDIATE``; use ``conn.execute`` only (never ``executescript``)."""


_V1_STATEMENTS = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE proposals (
        id TEXT PRIMARY KEY,
        retro_id TEXT NOT NULL,
        retro_key TEXT,
        candidate_id TEXT NOT NULL,
        candidate TEXT NOT NULL,
        dedupe_key TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT,
        refusal TEXT,
        last_revision_error TEXT,
        target_path TEXT,
        context_paths TEXT,
        tier TEXT,
        target_sha256 TEXT,
        target_size INTEGER,
        pre_sha256 TEXT,
        post_sha256 TEXT,
        source TEXT,
        revision INTEGER NOT NULL DEFAULT 0,
        runs INTEGER NOT NULL DEFAULT 0,
        outcome TEXT,
        rationale TEXT,
        replacements TEXT,
        plan_sha256 TEXT,
        labels TEXT NOT NULL DEFAULT '[]',
        csession_id TEXT,
        cost_usd REAL,
        num_turns INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        drafted_at TEXT,
        applied_at TEXT,
        undone_at TEXT,
        finished_at TEXT
    )""",
    # Plain, deliberately not UNIQUE: several rows may share a key (interface.md, Dedupe).
    "CREATE INDEX proposals_dedupe ON proposals (dedupe_key)",
    "CREATE INDEX proposals_candidate ON proposals (retro_id, candidate_id)",
    "CREATE INDEX proposals_state ON proposals (state, updated_at)",
    """CREATE TABLE runs (
        proposal_id TEXT NOT NULL REFERENCES proposals (id) ON DELETE CASCADE,
        run_number INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('draft', 'edit')),
        run_token TEXT,
        csession_id TEXT,
        state TEXT NOT NULL,
        outcome TEXT,
        end_reason TEXT,
        artifact_sha256 TEXT,
        PRIMARY KEY (proposal_id, run_number)
    )""",
    # The intent rows: the only source of apply recovery. A proposal with a row cannot be deleted.
    """CREATE TABLE applies (
        attempt_id TEXT PRIMARY KEY,
        proposal_id TEXT NOT NULL REFERENCES proposals (id),
        action TEXT NOT NULL CHECK (action IN ('accept', 'undo')),
        target_path TEXT NOT NULL,
        parent TEXT,
        pre_sha256 TEXT,
        post_sha256 TEXT,
        temp_name TEXT,
        backup_path TEXT,
        audit_offset INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        target_dev INTEGER,
        target_ino INTEGER,
        temp_ino INTEGER
    )""",
    "CREATE INDEX applies_proposal ON applies (proposal_id)",
    """CREATE TABLE draft_slots (
        day TEXT NOT NULL,
        source TEXT NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, source)
    )""",
    """CREATE TABLE scanned_retros (
        retro_id TEXT PRIMARY KEY,
        complete INTEGER NOT NULL DEFAULT 0,
        slots INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0,
        scanned_at TEXT NOT NULL
    )""",
    """CREATE TABLE scan_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        first_failure_at TEXT,
        last_failure_at TEXT,
        wedged_lease TEXT
    )""",
    # Lease rows (see leases.py). ``token`` is the compare-and-set fence: a takeover changes it.
    """CREATE TABLE leases (
        object_id TEXT PRIMARY KEY,
        token TEXT NOT NULL,
        holder_pid INTEGER NOT NULL,
        holder_start TEXT NOT NULL,
        started_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
)


def _migrate_1(conn: sqlite3.Connection) -> None:
    for statement in _V1_STATEMENTS:
        conn.execute(statement)


MIGRATIONS: tuple[Migration, ...] = (Migration(1, "initial schema", _migrate_1),)
"""Append only. TODO(#7, #18, #19, #26, #28, #32, #34, #35, #37, #38): each owns at most one
numbered migration here for the columns or tables it needs."""


def latest_version(migrations: Sequence[Migration] = MIGRATIONS) -> int:
    return migrations[-1].version


def _check_migrations(migrations: Sequence[Migration]) -> None:
    for index, migration in enumerate(migrations, start=1):
        if migration.version != index:
            raise ValueError("migrations must be numbered 1, 2, 3, ... without gaps")


def _schema(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not r[0].startswith("sqlite_")
    ]
    return {t: {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')} for t in tables}


def _read_version(conn: sqlite3.Connection) -> int:
    """The stored schema version; 0 for a database with no tables at all."""
    schema = _schema(conn)
    if not schema:
        return 0
    if "meta" not in schema:
        raise CliError("failed.store_unwritable", "The state store is not recognized.")
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (VERSION_KEY,)).fetchone()
    if row is None or not re.fullmatch(r"[0-9]{1,9}", str(row[0])):
        raise CliError("failed.store_unwritable", "The state store has no valid schema version.")
    return int(row[0])


def _migrate(conn: sqlite3.Connection, migrations: Sequence[Migration]) -> int:
    """Apply every pending migration, each in its own ``BEGIN IMMEDIATE`` transaction.

    The version is re-read under the write lock, so two processes opening a fresh database
    migrate it once. A migration that removes a table or a column is rolled back and refused.
    """
    target = latest_version(migrations)
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _read_version(conn)
            if current > target:
                raise CliError("refused.store_newer")
            if current == target:
                conn.execute("COMMIT")
                return current
            migration = migrations[current]
            before = _schema(conn)
            migration.apply(conn)
            after = _schema(conn)
            for table, columns in before.items():
                if table not in after or not columns <= after[table]:
                    raise RuntimeError(f"migration {migration.version} is not additive")
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (VERSION_KEY, str(migration.version)),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


# --- The store --------------------------------------------------------------------------------


def unwritable(exc: sqlite3.Error | OSError) -> CliError:
    """Map a SQLite or OS failure to exit 12 ``store_unwritable`` (no database text leaks)."""
    kind = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
    return CliError("failed.store_unwritable", f"The state store cannot be used ({kind}).")


class Store:
    """An open ``state.db`` connection (autocommit; transactions are explicit)."""

    def __init__(self, conn: sqlite3.Connection, path: Path, version: int, newer: bool) -> None:
        self.conn = conn
        self.path = path
        self.version = version
        self.newer = newer
        """True only for a store opened with ``tolerate_newer``: read-only, never migrated."""

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` ... commit; roll back on any exception.

        SQLite failures become ``CliError`` ``failed.store_unwritable``; a ``CliError`` or any
        other exception raised by the body rolls back and propagates unchanged. No lock or
        lease may be held across a wait for a person, so keep the body short.
        """
        if self.newer:
            raise CliError("refused.store_newer")
        if self.conn.in_transaction:
            raise RuntimeError("write() cannot be nested")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise unwritable(exc) from exc
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except sqlite3.Error as exc:
            self._rollback()
            raise unwritable(exc) from exc
        except BaseException:
            self._rollback()
            raise

    def _rollback(self) -> None:
        if self.conn.in_transaction:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """A consistent snapshot for several reads (a deferred transaction)."""
        try:
            self.conn.execute("BEGIN")
            try:
                yield self.conn
            finally:
                self._rollback()
        except sqlite3.Error as exc:
            self._rollback()
            raise unwritable(exc) from exc


def open_store(
    *,
    tolerate_newer: bool = False,
    migrations: Sequence[Migration] = MIGRATIONS,
    state: statedir.StateDir | None = None,
) -> Store:
    """Check the state directory, open ``state.db`` and migrate it to the latest version.

    Exit 20 ``state_unsafe`` for an unsafe directory or file; exit 20 ``store_newer`` for a
    database written by a newer version, unless ``tolerate_newer`` (``validate``), which
    returns a read-only store with ``newer`` set and changes nothing; exit 12 ``store_unwritable``
    for any SQLite or OS failure.
    """
    _check_migrations(migrations)
    state = state or statedir.ensure_state_dir()
    path = state.db_path
    try:
        gateway.create_private_file(path)
    except OSError as exc:
        raise unwritable(exc) from exc
    statedir.check_file(path)
    try:
        conn = sqlite3.connect(
            str(path), timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None, check_same_thread=True
        )
    except sqlite3.Error as exc:
        raise unwritable(exc) from exc
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        version = _read_version(conn)
        target = latest_version(migrations)
        if version > target:
            if not tolerate_newer:
                raise CliError("refused.store_newer")
            conn.execute("PRAGMA query_only = ON")
            return Store(conn, path, version, newer=True)
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            raise CliError("failed.store_unwritable", "The state store cannot use WAL.")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        version = _migrate(conn, migrations)
        for suffix in ("-wal", "-shm"):
            side = path.with_name(path.name + suffix)
            if side.exists() or side.is_symlink():
                statedir.check_file(side)
        return Store(conn, path, version, newer=False)
    except sqlite3.Error as exc:
        conn.close()
        raise unwritable(exc) from exc
    except BaseException:
        conn.close()
        raise


# --- Compare-and-set --------------------------------------------------------------------------

_IDENT = re.compile(r"[a-z][a-z0-9_]*")


def _idents(names: Sequence[str]) -> None:
    for name in names:
        if not _IDENT.fullmatch(name):
            raise ValueError(f"bad column name {name!r}")


def cas_proposal(
    tx: sqlite3.Connection,
    proposal_id: str,
    *,
    expected: str | Sequence[str],
    values: Mapping[str, Any],
    lease_free: bool = False,
    now: datetime | None = None,
) -> None:
    """``UPDATE proposals SET ... WHERE id = ? AND state IN (expected)`` or raise exit 20.

    ``tx`` is the connection inside ``Store.write()``. ``values`` are the new column values
    (column names are checked; values are bound parameters). With ``lease_free=True`` (a writer
    that does not hold the proposal's lease: supersede, expiry, prune cleanup, ``reject``) the
    condition also requires no ``applies`` row and no live lease on the proposal.

    Zero rows updated raises ``CliError``: ``not_found`` (exit 10) when the proposal does not
    exist; for a lease-free writer ``already_running`` when an ``applies`` row or a live lease
    exists; otherwise ``not_ready`` with ``details.state`` (the current state) and
    ``details.expected``. A lease still counts as live while its expiry is in the future, even
    an implausibly far one (a clock set back): this errs toward refusing.
    """
    if not tx.in_transaction:
        raise RuntimeError("cas_proposal needs the transaction of Store.write()")
    states = [expected] if isinstance(expected, str) else list(expected)
    if not states or not values:
        raise ValueError("expected states and values are required")
    _idents(list(values))
    moment = format_ts(now or gateway.now())
    sets = ", ".join(f"{col} = ?" for col in values)
    marks = ", ".join("?" for _ in states)
    sql = f"UPDATE proposals SET {sets} WHERE id = ? AND state IN ({marks})"
    params: list[Any] = [*values.values(), proposal_id, *states]
    if lease_free:
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM applies WHERE proposal_id = proposals.id)"
            " AND NOT EXISTS (SELECT 1 FROM leases WHERE object_id = proposals.id"
            " AND expires_at > ?)"
        )
        params.append(moment)
    try:
        updated = tx.execute(sql, params).rowcount
    except sqlite3.Error as exc:
        raise unwritable(exc) from exc
    if updated == 1:
        return
    row = tx.execute("SELECT state FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise CliError("not_found")
    if lease_free:
        busy = tx.execute(
            "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?) "
            "OR EXISTS (SELECT 1 FROM leases WHERE object_id = ? AND expires_at > ?)",
            (proposal_id, proposal_id, moment),
        ).fetchone()[0]
        if busy:
            raise CliError("refused.already_running")
    raise CliError(
        "refused.not_ready", state=row[0], expected=states[0] if len(states) == 1 else states
    )
