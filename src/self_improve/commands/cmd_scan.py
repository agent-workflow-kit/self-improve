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
    idgrammar,
    leases,
    log,
    proposals,
    recovery,
    render,
    retention,
    scan,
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
                # TODO(#38): the wedge report (a lease held for more than 2 hours).
                report = scan.Report()
                report.warn("already_running")
                lease = None
            if lease is not None:
                try:
                    runner = scan.Scan(inv, cfg, db, lease, limit=limit)
                    report = _locked(inv, cfg, db, runner, skill)
                finally:
                    scan.release(db, lease)
    if report.hard_error is not None:
        _log(inv, report)
        # TODO(#38): count the failure streak here (hard_error, a wedge, report.failed_all).
        raise report.hard_error
    _log(inv, report)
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
