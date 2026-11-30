"""Pre-image retention (docs/interface.md, Retention): which ``backups/<id>`` folders go.

The copy is written by ``apply`` (accept) and removed by ``apply`` (a failed accept, a finished
undo). This module decides the rest, for ``prune``:

* ``failed`` and ``undone`` keep none (removed on entry; a crash between the state change and
  the removal is repaired here);
* ``applied`` keeps it ``retention.backups`` after ``applied_at`` (a missing or malformed
  timestamp never expires it);
* ``stale`` and ``rejected`` keep it until the row is removed (a ``stale`` proposal can still be
  rejected, and its copy may be the only one of the original); a folder whose proposal row is
  gone is removed;
* any other state, a live lease or an ``applies`` row (an apply or recovery may still need it)
  keeps it.

Only folders named like a proposal id directly under ``backups/`` are looked at, every
directory is opened without following a link, and nothing outside ``backups/<id>`` is touched.
"""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Collection
from datetime import datetime

from . import apply, audit, gateway, leases, proposals, statedir
from .store import Store

_DROP_ON_ENTRY = ("failed", "undone")


def list_ids(state: statedir.StateDir) -> list[str]:
    """The proposal-id-shaped names under ``backups/`` (sorted); none when it does not exist."""
    root = backups = -1
    try:
        root = gateway.open_sync_dir_path(str(state.root))
        backups = gateway.open_sync_dir_at(root, "backups")
        names = [
            n
            for n in gateway.list_dir_fd(backups)
            if audit.PROPOSAL_ID_RE.match(n) is not None and _is_directory(backups, n)
        ]
    except OSError:
        return []
    finally:
        for fd in (backups, root):
            if fd >= 0:
                gateway.close_fd(fd)
    return sorted(names)


def _is_directory(backups: int, name: str) -> bool:
    """A real directory (a link or a file named like an id is never one)."""
    try:
        return stat.S_ISDIR(gateway.lstat_at(backups, name).st_mode)
    except OSError:
        return False


def removable_ids(
    db: Store,
    state: statedir.StateDir,
    *,
    backups_seconds: int,
    now: datetime,
    deleting: Collection[str] = (),
) -> list[str]:
    """The folders ``prune`` removes now. ``deleting`` are proposal rows about to be deleted
    (a ``--dry-run`` counts their folders as removed too)."""
    ids = list_ids(state)
    if not ids:
        return []
    cutoff = proposals.retention_cutoffs(
        proposals_seconds=0, backups_seconds=backups_seconds, open_seconds=0, now=now
    )[1]
    out: list[str] = []
    with db.read() as conn:
        for pid in ids:
            if _removable(conn, pid, cutoff, now, deleting):
                out.append(pid)
    return out


def _removable(
    conn: sqlite3.Connection, pid: str, cutoff: str, now: datetime, deleting: Collection[str]
) -> bool:
    busy = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)", (pid,)
    ).fetchone()[0]
    if busy or leases.is_live_in(conn, pid, now):
        return False
    found = conn.execute(
        "SELECT state, "
        f"({proposals.well_formed('applied_at')} AND applied_at < ?) "
        "FROM proposals WHERE id = ?",
        (cutoff, pid),
    ).fetchone()
    return (
        found is None
        or pid in deleting
        or found[0] in _DROP_ON_ENTRY
        or (found[0] == "applied" and bool(found[1]))
    )


def remove(
    db: Store,
    state: statedir.StateDir,
    ids: list[str],
    *,
    backups_seconds: int,
    now: datetime,
) -> tuple[int, int]:
    """Remove the folders of ``ids`` (best effort). Each id is checked again right before its
    folder goes: one that got a live lease or an ``applies`` row since ``removable_ids`` read it
    is kept (a lease taken after this check can still race the removal, as for any prune; the
    apply that holds it re-reads the copy and refuses ``backup_expired`` if it is gone).
    Returns ``(removed, failed)``: folders gone, and folders that should have gone but did not."""
    cutoff = proposals.retention_cutoffs(
        proposals_seconds=0, backups_seconds=backups_seconds, open_seconds=0, now=now
    )[1]
    removed = failed = 0
    for pid in ids:
        with db.read() as conn:
            if not _removable(conn, pid, cutoff, now, ()):
                continue
        if apply.remove_pre_image(state, pid):
            removed += 1
        elif _still_there(state, pid):
            failed += 1
    return removed, failed


def _still_there(state: statedir.StateDir, pid: str) -> bool:
    """True when ``backups/<id>`` still exists (links not followed). A folder a concurrent
    undo or accept already removed is not a failed cleanup."""
    root = backups = -1
    try:
        root = gateway.open_sync_dir_path(str(state.root))
        backups = gateway.open_sync_dir_at(root, "backups")
        gateway.lstat_at(backups, pid)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    finally:
        for fd in (backups, root):
            if fd >= 0:
                gateway.close_fd(fd)
