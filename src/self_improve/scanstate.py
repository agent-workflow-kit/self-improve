"""The scan failure streak and the wedged-lease report (``scan_state``, ``docs/interface.md`` scan).

Every write here is one ``BEGIN IMMEDIATE`` transaction, so overlapping callers (two cron scans,
a wedge report racing a finishing holder) serialize and each increment is counted once.

* ``settle`` is the end-of-call bookkeeping of a scan that holds the lease. It is fenced on the
  lease token: a scan whose lease was taken over changes nothing.
* ``report_wedge`` is called by a scan that could not take the lease. It only reads the held
  lease: it never renews, breaks or releases it. A lease started more than ``WEDGE_SECONDS`` ago
  is reported once per lease (``scan_state.wedged_lease`` holds a digest of the lease token, never
  the token itself) and counts as one failure in the same transaction.

The streak reaching exactly ``ATTENTION_AT`` is returned once; the caller fires ``post-attention``
after the lease is released. A crash between the commit and the hook loses that one notice (the
hook is best effort and at most once, never repeated).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from . import gateway, leases
from .store import Store, format_ts, lease_is_live, parse_ts

WEDGE_SECONDS = 2 * 60 * 60
"""A held ``scan`` lease older than this is reported (a fixed constant)."""
ATTENTION_AT = 3
"""``scan_failing`` fires when the streak reaches this count."""
_TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")


@dataclass(frozen=True)
class Streak:
    """A streak that just reached ``ATTENTION_AT``: the count and its first and last times."""

    count: int
    first: str
    last: str


@dataclass(frozen=True)
class Wedge:
    reported: bool
    streak: Streak | None = None


def lease_digest(token: str) -> str:
    """What ``wedged_lease`` stores for a lease: a digest, so the fencing token never leaks."""
    return hashlib.sha256(b"scan-lease:" + token.encode("utf-8")).hexdigest()[:32]


def _bump(tx: Any, stamp: str) -> Streak | None:
    tx.execute("INSERT OR IGNORE INTO scan_state (id) VALUES (1)")
    tx.execute(
        "UPDATE scan_state SET consecutive_failures = consecutive_failures + 1, "
        "first_failure_at = CASE WHEN consecutive_failures = 0 THEN ? ELSE first_failure_at END, "
        "last_failure_at = ? WHERE id = 1",
        (stamp, stamp),
    )
    count, first, last = tx.execute(
        "SELECT consecutive_failures, first_failure_at, last_failure_at FROM scan_state"
        " WHERE id = 1"
    ).fetchone()
    if count != ATTENTION_AT:
        return None
    if not (isinstance(first, str) and isinstance(last, str)):
        return None
    if not (_TS_RE.fullmatch(first) and _TS_RE.fullmatch(last)):
        return None  # a damaged row never reaches a hook payload
    return Streak(int(count), first, last)


def _reset(tx: Any) -> None:
    tx.execute(
        "UPDATE scan_state SET consecutive_failures = 0, first_failure_at = NULL, "
        "last_failure_at = NULL WHERE id = 1"
    )


def settle(db: Store, lease: leases.Lease, *, failure: bool, success: bool) -> Streak | None:
    """Count one failure (``failure``), reset the streak (``success``) or leave it (neither).

    Fenced on ``lease``: a lease that is no longer ours changes nothing. Returns the streak when
    this call brought it to ``ATTENTION_AT``.
    """
    if not (failure or success):
        return None
    with db.write() as tx:
        held = tx.execute(
            "SELECT 1 FROM leases WHERE object_id = ? AND token = ?",
            (lease.object_id, lease.token),
        ).fetchone()
        if held is None:
            return None
        if failure:
            return _bump(tx, format_ts(gateway.now()))
        _reset(tx)
    return None


def report_wedge(db: Store) -> Wedge:
    """Report the held ``scan`` lease once when it is older than ``WEDGE_SECONDS``.

    Reads first (the common held-and-young call writes nothing), then decides again inside the
    write transaction against the same row, so two reporters count the lease once.
    """
    now = gateway.now()
    with db.read() as conn:
        if not _wedged(conn.execute(_SELECT, ("scan",)).fetchone(), now):
            return Wedge(False)
    with db.write() as tx:
        row = tx.execute(_SELECT, ("scan",)).fetchone()
        if not _wedged(row, now):
            return Wedge(False)
        digest = lease_digest(row[0])
        tx.execute("INSERT OR IGNORE INTO scan_state (id) VALUES (1)")
        seen = tx.execute("SELECT wedged_lease FROM scan_state WHERE id = 1").fetchone()[0]
        if seen == digest:
            return Wedge(False)
        tx.execute("UPDATE scan_state SET wedged_lease = ? WHERE id = 1", (digest,))
        return Wedge(True, _bump(tx, format_ts(now)))


_SELECT = (
    "SELECT token, started_at, expires_at, holder_pid, holder_start FROM leases WHERE object_id = ?"
)


def _wedged(row: Any, now: Any) -> bool:
    """A live lease whose start is more than ``WEDGE_SECONDS`` in the past (unreadable: no)."""
    if row is None:
        return False
    try:
        started = parse_ts(row[1])
    except (TypeError, ValueError):
        return False
    if not lease_is_live(row[2], row[3], row[4], now):
        return False
    return now - started > timedelta(seconds=WEDGE_SECONDS)
