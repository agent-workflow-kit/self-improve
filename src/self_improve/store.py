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
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, overload
from urllib.parse import quote

from . import gateway, idgrammar, statedir
from .errors import CliError

if TYPE_CHECKING:
    from .leases import Lease

BUSY_TIMEOUT_MS = 5000
FIRST_RUN_RETRY_SECONDS = 10.0
"""Bound on retrying the first-run initialisation when the database is busy or locked."""
FIRST_RUN_RETRY_PAUSE = 0.05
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


# --- Lease liveness (one rule, shared by leases.py and cas_proposal) --------------------------

EXPIRY_SECONDS = 120
SKEW_SECONDS = 5


def holder_alive(holder_pid: int, holder_start: str) -> bool:
    """Whether the same process (pid and start token) still exists.

    A holder whose start token could not be read when it took the lease (stored empty) counts
    as alive while its pid exists, which is the conservative answer.
    """
    current = gateway.process_start_token(holder_pid)
    if current is None:
        return False
    return holder_start == "" or holder_start == current


def lease_is_live(expires_at: str, holder_pid: int, holder_start: str, now: datetime) -> bool:
    """The one liveness rule for a lease row.

    Expired (or an unparsable expiry) is not live. Up to ``EXPIRY_SECONDS + SKEW_SECONDS``
    ahead is live. Further ahead is impossible for a normal renewal (the clock was set back), so
    it is live only while its holder process still exists.
    """
    try:
        expiry = parse_ts(expires_at)
    except (ValueError, TypeError):
        return False
    if expiry <= now:
        return False
    if expiry - now > timedelta(seconds=EXPIRY_SECONDS + SKEW_SECONDS):
        return holder_alive(holder_pid, holder_start)
    return True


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


def _migrate_2(conn: sqlite3.Connection) -> None:
    # #19: whether the proposal was created by ``--again``; recovery of a draft that finished
    # after a crash needs it to decide the promotion (supersession) without the original call.
    conn.execute("ALTER TABLE proposals ADD COLUMN again INTEGER NOT NULL DEFAULT 0")


def _migrate_3(conn: sqlite3.Connection) -> None:
    # #25: the closed ``context_truncated`` / ``context_skipped`` names of the last staged run, a
    # JSON array; ``show`` reads them (the warnings of a review view).
    conn.execute("ALTER TABLE proposals ADD COLUMN context_warnings TEXT")


def _migrate_4(conn: sqlite3.Connection) -> None:
    # #34: the size of the planned post-image, so recovery of a written outcome records the
    # written size even when the user edited the target afterwards.
    conn.execute("ALTER TABLE applies ADD COLUMN post_size INTEGER")


def _migrate_5(conn: sqlite3.Connection) -> None:
    # #28: the hash of the target a run staged (recovery validates a finished run against it) and
    # the record of a draft session already forgotten (``prune`` retries only the others).
    conn.execute("ALTER TABLE runs ADD COLUMN target_sha256 TEXT")
    conn.execute(
        """CREATE TABLE session_cleanup (
            proposal_id TEXT PRIMARY KEY REFERENCES proposals (id) ON DELETE CASCADE,
            csession_id TEXT NOT NULL,
            result TEXT NOT NULL,
            done_at TEXT NOT NULL
        )"""
    )


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "initial schema", _migrate_1),
    Migration(2, "proposal again flag", _migrate_2),
    Migration(3, "staged context warnings", _migrate_3),
    Migration(4, "apply post-image size", _migrate_4),
    Migration(5, "run target hash and session cleanup", _migrate_5),
)
"""Append only: each issue owns at most one numbered migration here for the columns or tables it
needs. #7 (audit pairs and the hash-only log) writes files, not state.db, and owns none; #37 and
#38 (scan) use the ``scanned_retros`` and ``scan_state`` tables of migration 1 and own none."""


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


def _unrecognized(message: str) -> CliError:
    return CliError("failed.store_unwritable", message, retryable=False)


def _read_version(conn: sqlite3.Connection) -> int:
    """The stored schema version; 0 for a database with no tables at all.

    A database with tables but no ``meta`` table, no version row, or a version that is not a
    positive decimal number is unrecognized: permanent (not retryable) and never migrated.
    """
    schema = _schema(conn)
    if not schema:
        return 0
    if "meta" not in schema:
        raise _unrecognized("The state store is not recognized.")
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (VERSION_KEY,)).fetchone()
    text = str(row[0]) if row is not None else ""
    if not re.fullmatch(r"[0-9]+", text) or int(text) == 0:
        raise _unrecognized("The state store has no valid schema version.")
    return int(text)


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

    def __init__(
        self,
        conn: sqlite3.Connection,
        path: Path,
        version: int,
        newer: bool,
        read_only: bool = False,
    ) -> None:
        self.read_only = read_only
        """True for a store opened with ``read_only``: never migrated, never written."""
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

        SQLite operational and database failures (busy, locked, full, I/O, corrupt) become
        ``CliError`` ``failed.store_unwritable``; a ``CliError``, an ``IntegrityError`` or any
        other exception raised by the body rolls back and propagates unchanged. No lock or
        lease may be held across a wait for a person, so keep the body short.
        """
        if self.newer:
            raise CliError("refused.store_newer")
        if self.read_only:
            raise CliError(
                "failed.store_unwritable", "The state store was opened read-only.", retryable=False
            )
        if self.conn.in_transaction:
            raise RuntimeError("write() cannot be nested")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise unwritable(exc) from exc
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            self._rollback()  # a constraint violation is a caller bug, not an unwritable store
            raise
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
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


def _check_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.exists() or side.is_symlink():
            statedir.check_file(side)


@overload
def open_store(
    *,
    tolerate_newer: bool = ...,
    migrations: Sequence[Migration] = ...,
    state: statedir.StateDir | None = ...,
    read_only: Literal[False] = ...,
) -> Store: ...
@overload
def open_store(
    *,
    tolerate_newer: bool = ...,
    migrations: Sequence[Migration] = ...,
    state: statedir.StateDir | None = ...,
    read_only: bool,
) -> Store | None: ...
def open_store(
    *,
    tolerate_newer: bool = False,
    migrations: Sequence[Migration] = MIGRATIONS,
    state: statedir.StateDir | None = None,
    read_only: bool = False,
) -> Store | None:
    """Check the state directory, open ``state.db`` and migrate it to the latest version.

    Exit 20 ``state_unsafe`` for an unsafe directory or file; exit 20 ``store_newer`` for a
    database written by a newer version, unless ``tolerate_newer`` (``validate``), which
    returns a read-only store with ``newer`` set and changes nothing; exit 12 ``store_unwritable``
    for any SQLite or OS failure.

    ``read_only`` (``validate``) creates no directory or database file, writes no pragma, never
    migrates and never modifies ``state.db``; SQLite may create transient 0600 ``-wal``/``-shm``
    sidecars next to an existing database (a ``mode=ro`` connection needs them for shared
    memory), which are checked like any state file. It returns ``None`` when the state directory or
    ``state.db`` does not exist, still runs the safety checks on what exists, and returns a
    store whose ``write()`` refuses (an older database keeps its older ``version``).
    """
    _check_migrations(migrations)
    if read_only:
        return _open_read_only(tolerate_newer, migrations, state)
    state = state or statedir.ensure_state_dir()
    path = state.db_path
    try:
        gateway.create_private_file(path)
    except OSError as exc:
        raise unwritable(exc) from exc
    statedir.check_file(path)
    _check_sidecars(path)  # before the first connect: a bad sidecar must not be written through
    deadline = gateway.monotonic() + FIRST_RUN_RETRY_SECONDS
    while True:
        try:
            conn = sqlite3.connect(
                str(path),
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
                check_same_thread=True,
            )
        except sqlite3.Error as exc:
            raise unwritable(exc) from exc
        try:
            return _initialise(conn, path, tolerate_newer, migrations)
        except sqlite3.Error as exc:
            conn.close()
            if _is_contention(exc) and gateway.monotonic() < deadline:
                gateway.sleep(FIRST_RUN_RETRY_PAUSE)
                continue
            raise unwritable(exc) from exc
        except BaseException:
            conn.close()
            raise


def _is_contention(exc: sqlite3.Error) -> bool:
    """SQLITE_BUSY or SQLITE_LOCKED only: permission, disk and corruption errors never retry."""
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _initialise(
    conn: sqlite3.Connection, path: Path, tolerate_newer: bool, migrations: Sequence[Migration]
) -> Store:
    """Pragmas, WAL and migrations on a fresh connection; safe to repeat from the top.

    Two processes creating the same new database can get SQLITE_BUSY from the journal-mode
    switch or the first read even with a busy timeout (SQLite skips the busy handler where
    waiting could deadlock), so the caller retries this whole sequence a bounded number of
    times.
    """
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
    _check_sidecars(path)
    return Store(conn, path, version, newer=False)


def _open_read_only(
    tolerate_newer: bool, migrations: Sequence[Migration], state: statedir.StateDir | None
) -> Store | None:
    state = state or statedir.existing_state_dir()
    if state is None:
        return None
    path = state.db_path
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise unwritable(exc) from exc
    statedir.check_file(path)
    _check_sidecars(path)
    # No ``immutable=1``: it races with a concurrent writer. A mode=ro connection may create
    # transient 0600 ``-wal``/``-shm`` sidecars next to an existing database; they are checked
    # below like any state file. It never creates the database itself and never modifies it.
    try:
        conn = sqlite3.connect(
            f"file:{quote(str(path))}?mode=ro",
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=True,
        )
    except sqlite3.Error as exc:
        raise unwritable(exc) from exc
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only = ON")
        version = _read_version(conn)
        newer = version > latest_version(migrations)
        if newer and not tolerate_newer:
            raise CliError("refused.store_newer")
        _check_sidecars(path)
        return Store(conn, path, version, newer=newer, read_only=True)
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
    lease: Lease | None = None,
    now: datetime | None = None,
) -> None:
    """``UPDATE proposals SET ... WHERE id = ? AND state IN (expected)`` or raise exit 20.

    ``tx`` is the connection inside ``Store.write()``. ``values`` are the new column values
    (every key must be a column of ``proposals`` other than ``id``; values are bound
    parameters). With ``lease_free=True`` (a writer that does not hold the proposal's lease:
    supersede, expiry, prune cleanup, ``reject``) the condition also requires no ``applies`` row
    and no live lease on the proposal. With ``lease`` (the holder's token) the write is fenced:
    the proposal's lease row must still carry that token and be live.

    Liveness is the single rule of ``lease_is_live`` (shared with ``leases.acquire``), evaluated
    inside this transaction: an expired or unparsable expiry is free; an expiry implausibly far
    ahead counts only while its holder process exists.

    Zero rows updated raises ``CliError``: ``not_found`` (exit 10) when the proposal does not
    exist; ``already_running`` for a lease-free writer blocked by an ``applies`` row or a live
    lease, or for a fenced writer that lost its lease; otherwise ``not_ready`` with
    ``details.state`` (the current state) and ``details.expected``.
    """
    if not tx.in_transaction:
        raise RuntimeError("cas_proposal needs the transaction of Store.write()")
    if lease_free and lease is not None:
        raise ValueError("lease_free and lease are mutually exclusive")
    states = [expected] if isinstance(expected, str) else list(expected)
    if not states or not values:
        raise ValueError("expected states and values are required")
    _idents(list(values))
    columns = {r[1] for r in tx.execute("PRAGMA table_info(proposals)")}
    for col in values:
        if col == "id" or col not in columns:
            raise ValueError(f"cannot set column {col!r} of proposals")
    when = now or gateway.now()
    lease_row = tx.execute(
        "SELECT token, expires_at, holder_pid, holder_start FROM leases WHERE object_id = ?",
        (proposal_id,),
    ).fetchone()
    live = False
    token = None
    if lease_row is not None:
        token = lease_row[0]
        live = lease_is_live(lease_row[1], lease_row[2], lease_row[3], when)
    lease_blocked = lease_free and live
    fenced_out = lease is not None and not (live and token == lease.token)
    sets = ", ".join(f"{col} = ?" for col in values)
    marks = ", ".join("?" for _ in states)
    sql = f"UPDATE proposals SET {sets} WHERE id = ? AND state IN ({marks})"
    params: list[Any] = [*values.values(), proposal_id, *states]
    if lease_free:
        sql += " AND NOT EXISTS (SELECT 1 FROM applies WHERE proposal_id = proposals.id)"
    updated = 0
    if not (lease_blocked or fenced_out):
        try:
            updated = tx.execute(sql, params).rowcount
        except sqlite3.Error as exc:
            raise unwritable(exc) from exc
    if updated == 1:
        return
    row = tx.execute("SELECT state FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise CliError("not_found")
    if row[0] not in idgrammar.STATES:  # a tampered row: fail closed, never echo its text
        raise CliError(
            "failed.store_unwritable",
            "The state store holds an unrecognized state.",
            retryable=False,
        )
    if fenced_out or lease_blocked:
        raise CliError("refused.already_running")
    if lease_free:
        has_applies = tx.execute(
            "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)", (proposal_id,)
        ).fetchone()[0]
        if has_applies:
            raise CliError("refused.already_running")
    raise CliError(
        "refused.not_ready", state=row[0], expected=states[0] if len(states) == 1 else states
    )
