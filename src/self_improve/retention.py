"""Retention work shared by ``prune`` and ``reject``: the prune run and the log of a state entry.

``prune`` is the only place proposal rows are deleted. Every state change goes through
``proposals.transition`` (or ``proposals.expire_open``, which calls it); this module never writes
the ``state`` column.

A prune run, in order: take the ``prune`` lease; ``retention.open`` expiry (``rejected``,
``expired``); delete the closed rows past their window in one transaction, re-checking each row
inside that transaction (a row that got a live lease, an ``applies`` row or a new state since
``removable_ids`` read it is kept); delete ``draft_slots`` rows older than 2 days; log the counts.
The log files and the audit file are never touched, and no file is removed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import gateway, leases, log, proposals
from .actor import Actor
from .errors import CliError
from .proposals import CLOSED_STATES, Proposal
from .store import Store, format_ts

SLOT_DAYS = 2
"""``draft_slots`` rows whose day is more than this many days before today (UTC) go."""
MAX_DECISION_IDS = log.MAX_DECISION_IDS


@dataclass
class Counts:
    proposals: int = 0
    backups: int = 0
    session_artifacts: int = 0
    sessions: int = 0
    temp_files: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "proposals": self.proposals,
            "backups": self.backups,
            "session_artifacts": self.session_artifacts,
            "sessions": self.sessions,
            "temp_files": self.temp_files,
        }


@dataclass
class Report:
    removed: Counts = field(default_factory=Counts)
    recoveries: list[dict[str, object]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    """Ids moved to ``rejected`` (``expired``) by this run (not part of the output)."""
    log_failed: bool = False


@dataclass(frozen=True)
class Windows:
    """The retention windows in seconds (``config.Config`` ``retention.*``)."""

    proposals: int
    backups: int
    open: int


def _cutoffs(windows: Windows, when: datetime) -> tuple[str, str]:
    closed = format_ts(when - timedelta(seconds=windows.proposals))
    kept = format_ts(when - timedelta(seconds=max(windows.proposals, windows.backups)))
    return closed, kept


def _delete_removable(db: Store, ids: list[str], windows: Windows, when: datetime) -> int:
    """Delete the rows of ``ids`` that are still removable, in one transaction."""
    closed_cutoff, applied_cutoff = _cutoffs(windows, when)
    marks = ", ".join("?" for _ in CLOSED_STATES)
    deleted = 0
    with db.write() as tx:
        for pid in ids:
            if leases.is_live_in(tx, pid, when):
                continue
            gone = tx.execute(
                "DELETE FROM proposals WHERE id = ?"
                f" AND ((state IN ({marks}) AND finished_at < ?) OR (state = 'applied'"
                " AND applied_at < ?))"
                " AND NOT EXISTS (SELECT 1 FROM applies WHERE proposal_id = proposals.id)",
                (pid, *CLOSED_STATES, closed_cutoff, applied_cutoff),
            ).rowcount
            if gone == 1:
                tx.execute("DELETE FROM leases WHERE object_id = ?", (pid,))
                deleted += 1
    return deleted


def _prune_slots(db: Store, when: datetime) -> None:
    cutoff = (when.astimezone(UTC) - timedelta(days=SLOT_DAYS)).strftime("%Y-%m-%d")
    with db.write() as tx:
        tx.execute("DELETE FROM draft_slots WHERE day < ?", (cutoff,))


def count_removable(db: Store, windows: Windows) -> Report:
    """``--dry-run``: what a run would remove (nothing is written, no lease taken)."""
    when = gateway.now()
    report = Report()
    ids = proposals.removable_ids(
        db,
        proposals_seconds=windows.proposals,
        backups_seconds=windows.backups,
        now=when,
    )
    report.removed.proposals = len(ids)
    # TODO(#35): pre-images past retention.backups. TODO(#28): finished draft sessions and frozen
    # artifacts. TODO(#34): temp files recorded in intent rows and apply recovery.
    return report


def run(db: Store, windows: Windows, actor: Actor | None, *, decision_ids: list[str]) -> Report:
    """A real prune run. A live ``prune`` lease makes it a no-op with the warning
    ``already_running`` (exit 0, design guide 4.3).
    """
    report = Report()
    try:
        lease = leases.acquire(db, "prune")
    except CliError as exc:
        if exc.details.get("reason") != "already_running":
            raise
        report.warnings.append("already_running")
        return report
    try:
        when = gateway.now()
        # TODO(#34, #26, #32): recovery of expired applies rows and drafting or edit leases runs
        # here first and fills ``recoveries``.
        report.expired = proposals.expire_open(db, open_seconds=windows.open, now=when)
        # TODO(#28, #40): forget the draft sessions of the expired rows and fire their hooks.
        ids = proposals.removable_ids(
            db,
            proposals_seconds=windows.proposals,
            backups_seconds=windows.backups,
            now=when,
        )
        report.removed.proposals = _delete_removable(db, ids, windows, when)
        _prune_slots(db, when)
        # TODO(#35): pre-images; TODO(#28): sessions and artifacts; TODO(#34): temp files.
        report.log_failed = not _log_run(db, report, actor, decision_ids)
    finally:
        leases.release(db, lease)
    return report


def _log_run(db: Store, report: Report, actor: Actor | None, decision_ids: list[str]) -> bool:
    ok = True
    value = None if actor is None else actor.value
    with db.read() as conn:
        for pid in report.expired:
            row = proposals.get(conn, pid)
            if row is not None:
                ok = log_entered(row, actor, decision_ids) and ok
    counts = report.removed
    return (
        log.prune(
            proposals=counts.proposals,
            backups=counts.backups,
            session_artifacts=counts.session_artifacts,
            sessions=counts.sessions,
            temp_files=counts.temp_files,
            actor=value,
        )
        and ok
    )


def log_entered(p: Proposal, actor: Actor | None, decision_ids: list[str]) -> bool:
    """The ``proposal_state`` log record of a row that just entered its state; ``False`` when
    the append failed or the stored row holds a value the hash-only log refuses (never raises).
    """
    d = p.data
    try:
        return log.proposal_state(
            proposal_id=p.id,
            state=p.state,
            reason=d["reason"],
            retro_id=d["retro_id"],
            candidate_id=d["candidate_id"],
            revision=d["revision"],
            target_sha256=d["target_sha256"],
            csession_id=d["csession_id"],
            cost_usd=d["cost_usd"],
            num_turns=d["num_turns"],
            decision_ids=decision_ids,
            actor=None if actor is None else actor.value,
        )
    except ValueError:
        return False
