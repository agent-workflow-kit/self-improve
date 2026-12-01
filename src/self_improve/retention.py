"""Retention work shared by ``prune`` and ``reject``: the prune run and the log of a state entry.

``prune`` is the only place proposal rows are deleted. Every state change goes through
``proposals.transition`` (or ``proposals.expire_open``, which calls it); this module never writes
the ``state`` column.

A prune run, in order: take the ``prune`` lease; ``retention.open`` expiry (``rejected``,
``expired``); delete the closed rows past their window in one transaction, re-checking each row
inside that transaction (a row that got a live lease, an ``applies`` row or a new state since
``removable_ids`` read it is kept); delete ``draft_slots`` rows older than 2 days; log the counts.
The log files and the audit file are never touched; the only files removed are the pre-image
folders (``preimages``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import config, gateway, leases, log, proposals, sessioncleanup
from .actor import Actor
from .errors import CliError
from .proposals import Proposal
from .store import Store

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
    notes: list[str] = field(default_factory=list)
    """Lines for standard error (not part of the output document)."""


@dataclass(frozen=True)
class Windows:
    """The retention windows in seconds (``config.Config`` ``retention.*``)."""

    proposals: int
    backups: int
    open: int


def check_decision_ids(decision_ids: list[str]) -> None:
    """Exit 2 for too many ``--decision-id`` values (checked before the config is read)."""
    if len(decision_ids) > MAX_DECISION_IDS:
        raise CliError("usage", "Too many --decision-id values.", field="--decision-id")


def _delete_removable(db: Store, ids: list[str], windows: Windows, when: datetime) -> int:
    """Delete the rows of ``ids`` that are still removable, in one transaction."""
    closed_cutoff, applied_cutoff, _ = proposals.retention_cutoffs(
        proposals_seconds=windows.proposals,
        backups_seconds=windows.backups,
        open_seconds=windows.open,
        now=when,
    )
    params = proposals.removable_params(closed_cutoff, applied_cutoff)
    sql = f"DELETE FROM proposals WHERE id = ? AND {proposals.removable_where()}"
    deleted = 0
    with db.write() as tx:
        for pid in ids:
            if leases.is_live_in(tx, pid, when):
                continue
            if tx.execute(sql, (pid, *params)).rowcount == 1:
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
    from . import preimages, statedir

    report.removed.backups = len(
        preimages.removable_ids(
            db,
            statedir.StateDir(db.path.parent),
            backups_seconds=windows.backups,
            now=when,
            deleting=set(ids),
        )
    )
    report.removed.sessions, report.removed.session_artifacts = sessioncleanup.count_candidates(
        db, when
    )
    return report


def run(
    db: Store,
    windows: Windows,
    actor: Actor | None,
    *,
    decision_ids: list[str],
    cfg: config.Config | None = None,
) -> Report:
    """A real prune run. A live ``prune`` lease makes it a no-op with the warning
    ``already_running`` (exit 0, design guide 4.3).

    The lease is renewed before each phase (expiry, delete, slot prune, log), before each row and
    between the calls of a row in the recovery, the session sweep and the run-file sweep. When a
    renewal finds the lease taken over, the run stops at once: no further write and no prune log
    record, and the report carries ``already_running``.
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
        if not _renew(db, lease, report):
            return report
        when = gateway.now()
        # Recovery first (local import: ``apply`` uses this module's log helper): applies,
        # then drafting sessions and open edit runs (``recovery.py``; with a config only, since
        # a finished draft is validated against it). The prune lease is renewed before each row.
        from . import apply, statedir
        from . import recovery as recovery_mod

        state = statedir.StateDir(db.path.parent)
        if cfg is None:
            recovery = apply.recover(db, state)
        else:
            recovery = recovery_mod.recover_all(
                db, state, cfg, between=lambda: leases.renew(db, lease) is not None
            )
            if leases.renew(db, lease) is None:
                report.warnings.append("already_running")
                return report
        report.recoveries.extend(recovery.recovered)
        report.removed.temp_files += recovery.temp_files
        report.removed.sessions += recovery.sessions  # forgotten by the recovery of a draft
        report.removed.session_artifacts += recovery.session_artifacts
        report.warnings.extend(recovery.warnings)
        report.notes.extend(recovery.notes)
        report.expired = proposals.expire_open(db, open_seconds=windows.open, now=when)
        # No hook: an expired row enters ``rejected``, which is not an attention state (only
        # ``ready`` and ``failed`` fire ``post-attention``, issue #40).
        # Sessions first (also those of the rows just expired): a row is deleted only once its
        # session is forgotten, so a failed forget is retried by the next run, never lost.
        pending = _prune_sessions(db, lease, report)
        if pending is None:
            return report
        ids = [
            pid
            for pid in proposals.removable_ids(
                db,
                proposals_seconds=windows.proposals,
                backups_seconds=windows.backups,
                now=when,
            )
            if pid not in pending
        ]
        if not _renew(db, lease, report):
            return report
        report.removed.proposals = _delete_removable(db, ids, windows, when)
        if not _renew(db, lease, report):
            return report
        _prune_slots(db, when)
        _prune_pre_images(db, windows, when, report)
        if not _renew(db, lease, report):
            return report
        _prune_run_files(db, lease, report)
        if not _renew(db, lease, report):
            return report
        report.log_failed = not _log_run(db, report, actor, decision_ids)
    finally:
        leases.release(db, lease)
    return report


def _prune_sessions(db: Store, lease: leases.Lease, report: Report) -> set[str] | None:
    """Forget the sessions of closed proposals (the lease is renewed before each one). Returns
    the ids whose forget must be retried (their rows stay), or ``None`` when the lease was taken
    over. A call that failed is the warning ``cleanup_incomplete``: the next run retries it
    (``sessioncleanup`` records what is done)."""
    swept = sessioncleanup.sweep_sessions(db, lambda: leases.renew(db, lease) is not None)
    report.removed.sessions += swept.sessions
    report.removed.session_artifacts += swept.session_artifacts
    report.notes.extend(swept.notes)
    if swept.stopped:
        report.warnings.append("already_running")
        return None
    if swept.pending and "cleanup_incomplete" not in report.warnings:
        report.warnings.append("cleanup_incomplete")
    return swept.pending


def _prune_run_files(db: Store, lease: leases.Lease, report: Report) -> None:
    from . import statedir

    removed, incomplete = sessioncleanup.sweep_run_files(
        db,
        statedir.StateDir(db.path.parent),
        lambda: leases.renew(db, lease) is not None,  # before each proposal
    )
    report.removed.temp_files += removed
    if incomplete and "cleanup_incomplete" not in report.warnings:
        report.warnings.append("cleanup_incomplete")


def _prune_pre_images(db: Store, windows: Windows, when: datetime, report: Report) -> None:
    """Remove the pre-image folders past their retention (after the rows are deleted, so a
    deleted ``stale`` row's copy goes with it)."""
    from . import preimages, statedir

    state = statedir.StateDir(db.path.parent)
    ids = preimages.removable_ids(db, state, backups_seconds=windows.backups, now=when)
    report.removed.backups, failed = preimages.remove(
        db, state, ids, backups_seconds=windows.backups, now=when
    )
    if failed and "cleanup_incomplete" not in report.warnings:
        report.warnings.append("cleanup_incomplete")


def _renew(db: Store, lease: leases.Lease, report: Report) -> bool:
    """Extend the ``prune`` lease; ``False`` (and the warning) when it was taken over."""
    if leases.renew(db, lease) is None:
        report.warnings.append("already_running")
        return False
    return True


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
