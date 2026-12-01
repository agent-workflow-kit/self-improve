"""The scan loop: ``interface.md`` (scan) is normative.

``scan`` drafts unattended and can never accept. This module is the loop (filters, slots,
budgets, deadline, bookkeeping); ``commands/cmd_scan.py`` is the command around it (switches,
lease, recovery, output). One candidate goes through ``cmd_propose.run_candidate``, the same flow
as ``propose`` (steps 4 to 14, the ``pre-draft`` hook, the daily slot in ``BEGIN IMMEDIATE``), with
``cmd_propose.ScanMode`` changing only what scan must change: the ordinary-tier rule at step 7,
the admission test (budgets, per-retro cap, deadline) before step 8, the scan slot policy and the
shorter run timeout.

Money: a slot is spent in the transaction that inserts the row (``proposals.reserve_slot``), which
also enforces the daily limit, ``scan.max_per_day`` and ``scan.max_per_retro`` against the stored
counts, so overlapping callers (a second scan after a lease takeover, a manual ``propose``) cannot
overspend them. The in-memory per-call budget and the deadline are checked before that.

The failure streak, the wedged-lease report and the ``scan_failing`` attention live in
``scanstate.py`` and ``commands/cmd_scan.py``; ``Report.hard_error``, ``Report.failed_all`` and
``Report.considered`` carry what the streak needs. A draft that ended ``session_timeout`` while its
run timeout was shortened to the time left was ended by scan's own deadline, not by a fault: it is
counted in ``Report.deadline_timeouts`` and left out of the streak (neither a failure nor a
success). "Shortened" means cut below what an uncut call could give, ``min(draft.timeout,
DEADLINE_SECONDS)``, by more than ``SHORTENED_TOLERANCE``, and only when an earlier candidate of
the same call already started a model run (the first run of a call is never neutral); a run that
ended on the turn limit (``runs.end_reason`` ``max_turns``) is never neutral.
"""

from __future__ import annotations

import argparse
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import (
    config,
    draft,
    gateway,
    idgrammar,
    leases,
    prepare,
    proposals,
    resolve,
    retro,
    session,
    sigexit,
    store,
)
from .commands import cmd_propose
from .commands.base import Invocation
from .errors import CliError

DEADLINE_SECONDS = 30 * 60
"""The scan deadline, tested before every candidate (a fixed constant)."""
MIN_RUN_SECONDS = 60.0
"""No run starts with less time than this left."""
SHORTENED_TOLERANCE = 1.0
"""A run timeout this close to what an uncut call gets is not counted as cut by the deadline."""
MAX_RETROS_SHOWN = 20
ABANDON_AFTER = 3
"""``retro show`` failures (calls, kept per retro) after which a retro is abandoned."""
WARNINGS = ("already_running", "retro_list_truncated", "recovery_busy", "recovery_pending",
            "scan_wedged", "retro_abandoned")  # fmt: skip


@dataclass
class Report:
    retros: int = 0
    drafted: int = 0
    unresolved: int = 0
    failed: int = 0
    skipped: int = 0
    filtered: int = 0
    capped: int = 0
    deferred: int = 0
    proposals: list[proposals.Proposal] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hard_error: CliError | None = None
    deadline_timeouts: int = 0
    """Failed drafts whose ``session_timeout`` came from a run timeout shortened by the deadline."""
    considered: int = 0
    """``drafted`` minus ``deadline_timeouts``: the drafts the streak judges."""
    failed_all: bool = False
    """``considered > 0`` and every considered draft ended ``failed`` (for the streak)."""

    def warn(self, name: str) -> None:
        if name in WARNINGS and name not in self.warnings:
            self.warnings.append(name)

    def counts(self) -> dict[str, int]:
        names = ("retros", "drafted", "unresolved", "failed", "skipped", "filtered", "capped",
                 "deferred")  # fmt: skip
        return {n: getattr(self, n) for n in names}


class Scan:
    """One call. ``lease`` and ``db`` are ``None`` only under ``--dry-run`` (``db`` may be
    ``None`` there when no store exists yet)."""

    def __init__(
        self,
        inv: Invocation,
        cfg: config.Config,
        db: store.Store | None,
        lease: leases.Lease | None,
        *,
        limit: int | None,
    ) -> None:
        self.inv, self.cfg, self.db, self.lease = inv, cfg, db, lease
        self.dry_run = inv.dry_run
        self.report = Report()
        self.deadline = 0.0  # set by ``run`` (after recovery, which can be slow)
        self.budget = min(int(cfg.get("scan.max_per_run")), limit if limit is not None else 10**9)
        self.slots = 0
        self.dry_retro_slots: dict[str, int] = {}
        self.complete_now: set[str] = set()
        self.lost = False
        self.stop = False
        self.signal: sigexit.SignalExit | None = None
        self.shortened = False
        """Whether the last run timeout was cut to the time left (set by ``_run_timeout``)."""
        self.asked = False
        """Whether ``_run_timeout`` was asked for the candidate in hand (it is asked twice)."""
        self.earlier_run = False
        """Whether an earlier candidate of this call prepared a model run (the first never is
        deadline-cut)."""

    # -- the lease ------------------------------------------------------------------------------

    def renew(self) -> bool:
        """Extend the scan lease; ``False`` (and the stop flag) when it was taken over."""
        if self.lease is None or self.db is None:
            return True
        if self.lost:
            return False
        if leases.renew(self.db, self.lease) is None:
            self.lost = self.stop = True
            self.report.warn("already_running")
            return False
        return True

    def tick(self) -> None:
        if not self.renew():
            raise session.LeaseLost

    def note_signal(self, stop: sigexit.SignalExit) -> None:
        """A signal the ``post-attention`` hook swallowed: the candidate keeps its stored result,
        then ``run`` re-raises it before the next candidate starts."""
        self.signal = self.signal or stop
        self.stop = True

    def _fenced(self, tx: Any) -> bool:
        """Inside a write transaction: whether the scan lease row is still ours."""
        if self.lease is None:
            return True
        row = tx.execute(
            "SELECT 1 FROM leases WHERE object_id = ? AND token = ?",
            (self.lease.object_id, self.lease.token),
        ).fetchone()
        return row is not None

    # -- bookkeeping (scanned_retros) -----------------------------------------------------------

    def _complete_ids(self) -> set[str]:
        if self.db is None:
            return set()
        with self.db.read() as conn:
            return {
                r[0] for r in conn.execute("SELECT retro_id FROM scanned_retros WHERE complete = 1")
            }

    def _retro_slots(self, retro_id: str) -> int:
        spent = self.dry_retro_slots.get(retro_id, 0)
        if self.db is None:
            return spent
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT slots FROM scanned_retros WHERE retro_id = ?", (retro_id,)
            ).fetchone()
        return spent + (0 if row is None else int(row[0]))

    def _day_spent(self) -> tuple[int, int]:
        """``(all slots, scan slots)`` of today's UTC day (this call's, too, in a dry run)."""
        day = gateway.now().strftime("%Y-%m-%d")
        total = scan_only = 0
        if self.db is not None:
            with self.db.read() as conn:
                rows = conn.execute(
                    "SELECT source, count FROM draft_slots WHERE day = ?", (day,)
                ).fetchall()
            total = sum(int(r[1]) for r in rows)
            scan_only = sum(int(r[1]) for r in rows if r[0] == "scan")
        if self.dry_run:
            total += self.slots
            scan_only += self.slots
        return total, scan_only

    def _write(self, sql: str, args: tuple[Any, ...]) -> bool:
        """One fenced write; ``False`` (and stop) when the lease is no longer ours."""
        if self.db is None or self.dry_run:
            return True
        with self.db.write() as tx:
            if not self._fenced(tx):
                self.lost = self.stop = True
                self.report.warn("already_running")
                return False
            tx.execute(sql, args)
        return True

    def _mark_complete(self, retro_id: str) -> None:
        stamp = store.format_ts(gateway.now())
        if self._write(
            "INSERT INTO scanned_retros (retro_id, complete, slots, failures, scanned_at) "
            "VALUES (?, 1, 0, 0, ?) ON CONFLICT (retro_id) DO UPDATE SET complete = 1, "
            "scanned_at = excluded.scanned_at",
            (retro_id, stamp),
        ):
            self.complete_now.add(retro_id)

    def _count_failure(self, retro_id: str) -> int:
        """Add one ``retro show`` failure to the retro's count; return the new count."""
        stamp = store.format_ts(gateway.now())
        if self.db is None or self.dry_run:
            return 1
        if not self._write(
            "INSERT INTO scanned_retros (retro_id, complete, slots, failures, scanned_at) "
            "VALUES (?, 0, 0, 1, ?) ON CONFLICT (retro_id) DO UPDATE SET failures = failures + 1, "
            "scanned_at = excluded.scanned_at",
            (retro_id, stamp),
        ):
            return 0
        with self.db.read() as conn:
            return int(
                conn.execute(
                    "SELECT failures FROM scanned_retros WHERE retro_id = ?", (retro_id,)
                ).fetchone()[0]
            )

    def _end_reason(self, proposal_id: str) -> str | None:
        """The end reason claude-session reported for the proposal's latest run (``timeout`` or
        ``max_turns`` for a ``session_timeout`` outcome), ``None`` when none is stored."""
        if self.db is None:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT end_reason FROM runs WHERE proposal_id = ?"
                " ORDER BY run_number DESC LIMIT 1",
                (proposal_id,),
            ).fetchone()
        return None if row is None else row[0]

    def _has_proposal(self, retro_id: str, candidate_id: str) -> bool:
        if self.db is None:
            return False
        with self.db.read() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM proposals WHERE retro_id = ? AND candidate_id = ? LIMIT 1",
                    (retro_id, candidate_id),
                ).fetchone()
                is not None
            )

    # -- admission ------------------------------------------------------------------------------

    def _admit(self, retro_id: str) -> Callable[[], None]:
        def admit() -> None:
            if self._retro_slots(retro_id) >= int(self.cfg.get("scan.max_per_retro")):
                raise cmd_propose.ScanStop("capped")
            total, scan_only = self._day_spent()
            if (
                self.slots >= self.budget
                or total >= int(self.cfg.get("limits.drafts_per_day"))
                or scan_only >= int(self.cfg.get("scan.max_per_day"))
            ):
                raise cmd_propose.ScanStop("deferred")
            if self.deadline - gateway.monotonic() < MIN_RUN_SECONDS:
                raise cmd_propose.ScanStop("deferred")

        return admit

    def _run_timeout(self) -> float:
        """``min(draft.timeout, time left)``; the 1-minute rule again, as the run is prepared and
        after the ``pre-draft`` hooks (a hook can take up to ten minutes): a ``CliError`` then
        fails the row ``session_not_started`` with no model run."""
        left = self.deadline - gateway.monotonic()
        if left < MIN_RUN_SECONDS:
            raise CliError("internal")
        full = float(self.cfg.get("draft.timeout"))
        # Only time spent on earlier model runs of this call is what the deadline cut: the
        # overhead before the first run (retro show, launch checks, hooks) never makes it neutral.
        self.shortened = self.earlier_run and (
            left < min(full, DEADLINE_SECONDS) - SHORTENED_TOLERANCE
        )
        self.asked = True
        return min(full, left)

    # -- the loop -------------------------------------------------------------------------------

    def run(self, skill: str) -> Report:
        report = self.report
        self.deadline = gateway.monotonic() + DEADLINE_SECONDS
        try:
            draft.check_version()
            retro.check_version()
            rows, truncated = retro.list_done()
        except CliError as exc:
            report.hard_error = exc
            return report
        if truncated:
            report.warn("retro_list_truncated")
        complete = self._complete_ids()
        eligible = [r.id for r in rows if not r.superseded and r.id not in complete]
        tctx = resolve.build_context(self.cfg)
        screen = prepare.Screen.of(self.cfg)
        launch = cmd_propose._Launch(self.cfg, skill, None, dry_run=self.dry_run)
        shown = 0
        for retro_id in eligible:
            if self.stop or shown == MAX_RETROS_SHOWN or gateway.monotonic() > self.deadline:
                break
            if not self.renew():
                break
            shown += 1  # every attempt counts toward the cap, a failed one too
            try:
                found = retro.show_done(retro_id)
            except CliError as exc:
                if exc.condition.code == "not_found":
                    self._mark_complete(retro_id)
                    continue
                failures = self._count_failure(retro_id)
                if self.lost:
                    break
                if failures >= ABANDON_AFTER:
                    self._mark_complete(retro_id)
                    report.warn("retro_abandoned")
                    continue
                report.hard_error = (
                    exc if exc.exit_code == 12 else CliError("failed.session_audit_error")
                )
                break
            if not self.renew():  # ``show`` can take a minute
                break
            report.retros += 1
            deferred = self._candidates(found, tctx, screen, launch)
            if self.lost:
                break
            if not deferred:
                self._mark_complete(retro_id)
        report.deferred = len([r for r in eligible if r not in self.complete_now])
        report.considered = report.drafted - report.deadline_timeouts
        report.failed_all = (
            report.considered > 0 and report.failed - report.deadline_timeouts == report.considered
        )
        return report

    def _candidates(
        self,
        found: retro.Retro,
        tctx: resolve.TargetContext,
        screen: prepare.Screen,
        launch: cmd_propose._Launch,
    ) -> bool:
        """Every candidate of one retro in order; ``True`` when the retro must stay incomplete."""
        report = self.report
        retro_id = found.id
        mode = cmd_propose.ScanMode(
            admit=self._admit(retro_id),
            run_timeout=self._run_timeout,
            slot=proposals.SlotPolicy(
                "scan",
                int(self.cfg.get("limits.drafts_per_day")),
                int(self.cfg.get("scan.max_per_day")),
                retro_id=retro_id,
                retro_cap=int(self.cfg.get("scan.max_per_retro")),
            ),
            tick=self.tick,
            on_signal=self.note_signal,
        )
        call = cmd_propose.Call(
            args=argparse.Namespace(again=False, model=None),
            cfg=self.cfg, tctx=tctx, screen=screen, db=self.db, retro=found,
            flag_path=None, context_paths=(),
            explicit=cmd_propose._Explicit(tctx, screen, ()),
            labels=[], launch=launch, budget=cmd_propose.parse.ParseBudget(), inv=self.inv,
            dry_run=self.dry_run,
            scan=mode,
        )  # fmt: skip
        risks, classes = self.cfg.get("scan.risk"), self.cfg.get("scan.classes")
        for item in found.candidates[: retro.CANDIDATES_MAX]:
            cid = item.get("id")
            if not isinstance(cid, str) or idgrammar.CANDIDATE_RE.fullmatch(cid) is None:
                report.filtered += 1
                continue
            if self._has_proposal(retro_id, cid):
                report.skipped += 1
                continue
            try:
                snapshot = found.snapshot(cid)
            except CliError:
                snapshot = None
            if (
                snapshot is None
                or snapshot["risk"] not in risks
                or snapshot["target_class"] not in classes
            ):
                report.filtered += 1
                continue
            if not self.renew():  # nothing is read, stored or spent for a lost lease
                return True
            call.budget = cmd_propose.parse.ParseBudget()  # one per candidate, as ``propose`` does
            deferred = self._one(call, cid)
            if self.signal is not None:
                raise self.signal
            if not self.renew():
                return True
            if deferred or self.stop:
                return True
        return False

    def _one(self, call: cmd_propose.Call, cid: str) -> bool:
        """Run one candidate and count it; ``True`` when the retro must stay incomplete."""
        report = self.report
        try:
            self.shortened = False
            self.earlier_run = self.earlier_run or self.asked
            self.asked = False
            out = cmd_propose.run_candidate(call, cid)
        except cmd_propose.ScanFiltered:
            report.filtered += 1
            return False
        except cmd_propose.ScanStop as stop:
            if stop.kind == "capped":
                report.capped += 1
                return False
            self.stop = True
            return True
        except proposals.RetroSlotCap:
            report.capped += 1
            return False
        except session.LeaseLost:  # ``tick`` found the scan lease taken over (it set the flags)
            self.lost = self.stop = True
            report.warn("already_running")
            return True
        except CliError as exc:
            reason = exc.details.get("reason")
            if reason == "daily_limit":
                self.stop = True
                return True
            if reason == "already_running":
                report.skipped += 1
                return False
            report.hard_error = report.hard_error or exc
            self.stop = True
            return True
        except Exception:  # a bug or an OSError before the row exists: end the call, log it
            report.hard_error = report.hard_error or CliError("internal")
            self.stop = True
            return True
        if out.error is not None and out.error.details.get("reason") == "already_running":
            # The lease was lost before or during the run (the row stays ``drafting`` for
            # recovery): not drafted, not failed.
            report.skipped += 1
            self.slots += 1  # the slot was spent with the row
            return True
        if out.action == "existing":
            report.skipped += 1
            return False
        if out.row is not None:
            report.proposals.append(out.row)
        if out.action == "unresolved":
            report.unresolved += 1
            return False
        if out.action == "draft":
            report.drafted += 1
            self.slots += 1
            if self.dry_run:
                self.dry_retro_slots[call.retro.id] = self.dry_retro_slots.get(call.retro.id, 0) + 1
            if out.row is not None and out.row.state == "failed":
                report.failed += 1
                if (
                    out.row.data.get("reason") == "session_timeout"
                    and self.shortened
                    and self._end_reason(out.row.id) == "timeout"
                ):
                    report.deadline_timeouts += 1
        return False


def release(db: store.Store, lease: leases.Lease) -> None:
    with contextlib.suppress(Exception):
        leases.release(db, lease)
