"""Leases: one row per object id (a proposal id, ``scan`` or ``prune``) in ``state.db``.

A lease is ``(holder_pid, holder_start, expires_at)`` plus a random ``token`` that fences every
later write: renewal and release match the token, so a holder whose lease was taken over can
never renew or release the new holder's row, even if the pid was reused. The holder renews every
``RENEW_SECONDS`` and the lease expires ``EXPIRY_SECONDS`` after the last renewal. Takeover
happens only after expiry, as a compare-and-set on the old token inside ``BEGIN IMMEDIATE``. A
dead holder does not shorten the wait: expiry is the only rule (a crash is recovered at the
next state-changing command once the lease has expired).

Clocks: expiry is wall-clock UTC text, because the row is shared between processes. A clock set
forward can expire a live lease early; its holder then finds ``renew`` returning ``None`` and
must stop. A clock set back leaves a lease that expires "too far" ahead; a lease more than
``EXPIRY_SECONDS + SKEW_SECONDS`` ahead is impossible for a normal renewal, so it counts as live
only while its holder process (pid and start token) still exists. That rule is
``store.lease_is_live``, shared by ``acquire``, ``is_live`` and ``store.cas_proposal``; an
unparsable expiry counts as expired.

Never hold a lease while waiting for a person.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import gateway, store
from .errors import CliError
from .store import Store, format_ts, lease_is_live

RENEW_SECONDS = 30
EXPIRY_SECONDS = store.EXPIRY_SECONDS
SKEW_SECONDS = store.SKEW_SECONDS
holder_alive = store.holder_alive


@dataclass(frozen=True)
class Lease:
    """What the holder keeps; ``token`` proves ownership on renew and release."""

    object_id: str
    token: str
    holder_pid: int
    holder_start: str
    expires_at: datetime


def is_live(store: Store, object_id: str) -> bool:
    """Whether ``object_id`` has a live lease (a read; races with takeover are expected)."""
    return is_live_in(store.conn, object_id, gateway.now())


def is_live_in(conn: sqlite3.Connection, object_id: str, now: datetime) -> bool:
    """``is_live`` on an open connection (inside ``Store.write()`` the answer cannot race)."""
    row = conn.execute(
        "SELECT expires_at, holder_pid, holder_start FROM leases WHERE object_id = ?",
        (object_id,),
    ).fetchone()
    return row is not None and lease_is_live(row[0], row[1], row[2], now)


def acquire(store: Store, object_id: str) -> Lease:
    """Take the lease on ``object_id`` or raise exit 20 ``already_running``.

    Creates the row, or takes over an expired one by compare-and-set on its old token. A live
    lease blocks, including one held by this very process.
    """
    with store.write() as tx:
        return acquire_in(tx, object_id)


def acquire_in(tx: sqlite3.Connection, object_id: str) -> Lease:
    """``acquire`` inside a transaction the caller already holds (``Store.write()``).

    Lets a row insert and its lease commit together, so a crash never leaves a ``drafting`` row
    without a lease or a lease without its row.
    """
    if not object_id:
        raise ValueError("object_id must not be empty")
    try:
        object_id.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("object_id must be valid text (no lone surrogates)") from None
    if not tx.in_transaction:
        raise RuntimeError("acquire_in needs the transaction of Store.write()")
    pid = gateway.getpid()
    start = gateway.process_start_token(pid) or ""
    token = secrets.token_hex(16)
    now = gateway.now()
    expires = now + timedelta(seconds=EXPIRY_SECONDS)
    row = tx.execute(
        "SELECT token, expires_at, holder_pid, holder_start FROM leases WHERE object_id = ?",
        (object_id,),
    ).fetchone()
    if row is None:
        try:
            tx.execute(
                "INSERT INTO leases (object_id, token, holder_pid, holder_start, started_at,"
                " expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (object_id, token, pid, start, format_ts(now), format_ts(expires)),
            )
        except sqlite3.IntegrityError:
            raise CliError("refused.already_running") from None
    else:
        if lease_is_live(row[1], row[2], row[3], now):
            raise CliError("refused.already_running")
        taken = tx.execute(
            "UPDATE leases SET token = ?, holder_pid = ?, holder_start = ?, started_at = ?,"
            " expires_at = ? WHERE object_id = ? AND token = ?",
            (token, pid, start, format_ts(now), format_ts(expires), object_id, row[0]),
        ).rowcount
        if taken != 1:
            raise CliError("refused.already_running")
    return Lease(object_id, token, pid, start, expires)


def renew(store: Store, lease: Lease, *, allow_lapsed: bool = True) -> Lease | None:
    """Extend the lease to ``EXPIRY_SECONDS`` from now; ``None`` when it was taken over.

    The match is on the token only: a holder that was slow but not replaced still renews. On
    ``None`` the caller no longer owns the object and must stop without writing.

    ``allow_lapsed=False`` also returns ``None`` for a lease whose stored expiry has already
    passed: lease-free writers (reject, expire, prune) may have changed the object meanwhile, so
    the holder must not revive the lease and go on (the apply sequence renews this way).
    """
    now = gateway.now()
    expires = now + timedelta(seconds=EXPIRY_SECONDS)
    sql = "UPDATE leases SET expires_at = ? WHERE object_id = ? AND token = ?"
    args: tuple[str, ...] = (format_ts(expires), lease.object_id, lease.token)
    if not allow_lapsed:
        sql += " AND expires_at > ?"
        args += (format_ts(now),)
    with store.write() as tx:
        updated = tx.execute(sql, args).rowcount
    if updated != 1:
        return None
    return Lease(lease.object_id, lease.token, lease.holder_pid, lease.holder_start, expires)


def release(store: Store, lease: Lease) -> bool:
    """Delete the row if it is still this holder's; ``False`` when it was taken over."""
    with store.write() as tx:
        return (
            tx.execute(
                "DELETE FROM leases WHERE object_id = ? AND token = ?",
                (lease.object_id, lease.token),
            ).rowcount
            == 1
        )
