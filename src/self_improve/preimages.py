"""Pre-image retention (docs/interface.md, Retention): which ``backups/<id>`` folders go.

The copy is written by ``apply`` (accept) and removed by ``apply`` (a failed accept, a finished
undo). This module decides the rest, for ``prune``:

* ``failed``, ``undone``, ``refused`` and ``rejected`` keep none (removed on entry; a crash
  between the state change and the removal is repaired here);
* ``applied`` keeps it ``retention.backups`` after ``applied_at`` (a missing or malformed
  timestamp never expires it);
* ``stale`` keeps it until the row is removed; a folder whose proposal row is gone is removed;
* any other state, a live lease or an ``applies`` row (an apply or recovery may still need it)
  keeps it.

Only folders named like a proposal id directly under ``backups/`` are looked at, every
directory is opened without following a link, and nothing outside ``backups/<id>`` is touched.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from . import apply, audit, gateway, leases, proposals, statedir
from .store import Store

_DROP_ON_ENTRY = ("failed", "undone", "refused", "rejected")


def list_ids(state: statedir.StateDir) -> list[str]:
    """The proposal-id-shaped names under ``backups/`` (sorted); none when it does not exist."""
    root = backups = -1
    try:
        root = gateway.open_sync_dir_path(str(state.root))
        backups = gateway.open_sync_dir_at(root, "backups")
        names = gateway.list_dir_fd(backups)
    except OSError:
        return []
    finally:
        for fd in (backups, root):
            if fd >= 0:
                gateway.close_fd(fd)
    return sorted(n for n in names if audit.PROPOSAL_ID_RE.match(n) is not None)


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
            busy = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)", (pid,)
            ).fetchone()[0]
            if busy or leases.is_live_in(conn, pid, now):
                continue
            found = conn.execute(
                "SELECT state, "
                f"({proposals.well_formed('applied_at')} AND applied_at < ?) "
                "FROM proposals WHERE id = ?",
                (cutoff, pid),
            ).fetchone()
            if (
                found is None
                or pid in deleting
                or found[0] in _DROP_ON_ENTRY
                or (found[0] == "applied" and found[1])
            ):
                out.append(pid)
    return out


def remove(state: statedir.StateDir, ids: list[str]) -> int:
    """Remove the folders of ``ids`` (best effort); the number that are gone afterwards."""
    return sum(1 for pid in ids if apply.remove_pre_image(state, pid))
