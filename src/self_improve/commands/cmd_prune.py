"""``prune``: apply the retention rules."""

from __future__ import annotations

import argparse

from .. import config, leases, retention, store
from .base import STATE_CHANGING, Command, Invocation


def configure(_parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    return None


def run(inv: Invocation) -> int:
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    cfg = config.load(strict=True)
    windows = retention.Windows(
        proposals=int(cfg.get("retention.proposals")),
        backups=int(cfg.get("retention.backups")),
        open=int(cfg.get("retention.open")),
    )
    if inv.dry_run:
        db = store.open_store(read_only=True)
        if db is None:
            report = retention.Report()
        else:
            with db:
                report = retention.count_removable(db, windows)
                if leases.is_live(db, "prune"):
                    report.warnings.append("already_running")
    else:
        with store.open_store() as db:
            report = retention.run(db, windows, inv.actor, decision_ids=inv.decision_ids, cfg=cfg)
    for note in report.notes:
        inv.note(note)
    if report.log_failed:
        inv.note("warning: the log record could not be written")
    document = {
        "dry_run": inv.dry_run,
        "removed": report.removed.as_dict(),
        "recoveries": report.recoveries,
        "warnings": report.warnings,
    }
    if inv.json:
        inv.emit(document)
    else:
        lost = "already_running" in report.warnings and not inv.dry_run
        wrote = bool(report.expired) or any(report.removed.as_dict().values())
        if lost:
            inv.say("prune is already running")
        if wrote or not lost:
            verb = "would remove" if inv.dry_run else "removed"
            parts = ", ".join(f"{n} {k}" for k, n in report.removed.as_dict().items())
            inv.say(f"{verb}: {parts}")
    return 0


COMMAND = Command(
    name="prune",
    help="remove expired proposals, backups and sessions",
    order=100,
    configure=configure,
    run=run,
    flags=STATE_CHANGING,
)
