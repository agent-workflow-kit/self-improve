"""``scan``: cron-safe batch drafting (``docs/interface.md``, scan).

Off unless ``scan.enabled``; refuses a lowered sandbox before any retro is read; takes the
``scan`` lease (a second caller exits 0 with "already running"), runs recovery, then the loop in
``scan.py``. It creates only drafts: nothing here imports the accept code or prompts.
"""

from __future__ import annotations

import argparse
from typing import Any

from .. import (
    config,
    draft,
    hooks,
    idgrammar,
    leases,
    log,
    proposals,
    recovery,
    render,
    retention,
    scan,
    scanstate,
    statedir,
    store,
)
from ..errors import CliError
from .base import STATE_CHANGING, Command, Invocation
from .cmd_propose import check_draft_tools


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", metavar="N", type=idgrammar.int_range_arg("--limit", 1, 100))


def _document(inv: Invocation, report: scan.Report) -> dict[str, Any]:
    document: dict[str, Any] = {
        **report.counts(),
        "proposals": [proposals.to_row(p) for p in report.proposals],
        "warnings": report.warnings,
    }
    if inv.dry_run:
        document["dry_run"] = True
    return document


def _log(inv: Invocation, report: scan.Report) -> None:
    counts = report.counts()
    if inv.dry_run or not any(counts.values()):
        return
    actor = None if inv.actor is None else inv.actor.value
    if not log.scan(**counts, actor=actor):
        inv.note("warning: the log record could not be written")


def _say(inv: Invocation, report: scan.Report) -> None:
    if "already_running" in report.warnings and not any(report.counts().values()):
        inv.say("scan is already running")
        return
    prefix = "would draft: " if inv.dry_run else ""
    inv.say(prefix + ", ".join(f"{n} {v}" for n, v in report.counts().items()))
    for p in report.proposals:
        d = p.data
        inv.say(render.escape_line(f"{p.id} {d['candidate_id']} {d['state']}"))


def run(inv: Invocation) -> int:
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    cfg = config.load(strict=True)
    if not cfg.get("scan.enabled"):
        raise CliError("nothing_to_do.scan_disabled")
    if cfg.get("draft.sandbox") != "required":
        raise CliError("failed.sandbox_lowered")
    check_draft_tools(cfg)
    skill = draft.check_skill_flag(None, cfg)
    limit = inv.args.limit
    report = scan.Report()
    attention: scanstate.Streak | None = None
    failure: Exception | None = None
    if inv.dry_run:
        db = store.open_store(read_only=True)
        try:
            runner = scan.Scan(inv, cfg, db, None, limit=limit)
            report = runner.run(skill)
            if db is not None and leases.is_live(db, "scan"):
                report.warn("already_running")
        finally:
            if db is not None:
                db.close()
    else:
        with store.open_store() as db:
            try:
                lease = leases.acquire(db, "scan")
            except CliError as exc:
                if exc.details.get("reason") != "already_running":
                    raise
                report = scan.Report()
                report.warn("already_running")
                lease = None
                attention = _report_wedge(inv, db, report)
            if lease is not None:
                try:
                    runner = scan.Scan(inv, cfg, db, lease, limit=limit)
                    try:
                        report = _locked(inv, cfg, db, runner, skill)
                    except Exception as exc:  # a hard failure outside the loop counts too
                        failure = exc
                        report = runner.report
                        report.hard_error = (
                            exc if isinstance(exc, CliError) else CliError("internal")
                        )
                    attention = _settle(inv, db, lease, report)
                finally:
                    scan.release(db, lease)
    _log(inv, report)
    if attention is not None:  # after the lease is released: no lease is held while a hook runs
        hooks.fire_scan_failing(
            cfg,
            consecutive_failures=attention.count,
            first_failed_at=attention.first,
            last_failed_at=attention.last,
        )
    if failure is not None:
        raise failure
    if report.hard_error is not None:
        raise report.hard_error
    document = _document(inv, report)
    if (
        not inv.dry_run
        and report.drafted == 0
        and report.unresolved == 0
        and "already_running" not in report.warnings
    ):
        raise CliError("nothing_to_do.no_new_candidates")
    if inv.json:
        inv.emit(document)
    else:
        _say(inv, report)
    return 0


def _report_wedge(inv: Invocation, db: store.Store, report: scan.Report) -> scanstate.Streak | None:
    """Report the held lease once when it is wedged (report only: it is never touched). A store
    error is noted and the call goes on as plain "already running". Never raises."""
    try:
        wedge = scanstate.report_wedge(db)
    except Exception:  # noqa: BLE001  # the wedge report must not turn "already running" into 12
        inv.note("warning: the wedged scan lease could not be checked")
        return None
    if not wedge.reported:
        return None
    report.warn("scan_wedged")
    inv.note("warning: scan_wedged")
    return wedge.streak


def _settle(
    inv: Invocation, db: store.Store, lease: leases.Lease, report: scan.Report
) -> scanstate.Streak | None:
    """The failure streak of this call: a hard failure or every judged draft failed is +1; a call
    that judged a draft and not all failed resets; anything else leaves it. Fenced on the lease,
    so a call that lost it changes nothing. Never raises."""
    failure = report.hard_error is not None or report.failed_all
    success = not failure and report.considered > 0
    try:
        return scanstate.settle(db, lease, failure=failure, success=success)
    except Exception:  # noqa: BLE001  # bookkeeping must not hide the call's own result
        inv.note("warning: the scan failure streak could not be recorded")
        return None


def _locked(
    inv: Invocation, cfg: config.Config, db: store.Store, runner: scan.Scan, skill: str
) -> scan.Report:
    """Recovery (after the lease, never under ``--dry-run``), then the loop."""
    recovered = recovery.recover_all(
        db, statedir.StateDir(db.path.parent), cfg, between=runner.renew
    )
    for name in recovered.warnings:
        runner.report.warn(name)
    if recovered.pending:
        runner.report.warn("recovery_pending")
    for note in recovered.notes:
        inv.note(note)
    if not runner.renew():
        return runner.report
    return runner.run(skill)


COMMAND = Command(
    name="scan",
    help="draft proposals for new candidates in batch (opt-in)",
    order=30,
    configure=configure,
    run=run,
    flags=STATE_CHANGING,
)
