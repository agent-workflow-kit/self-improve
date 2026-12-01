"""Recovery of drafting sessions by the stored session id (docs/interface.md, Draft launch item
12 "Recovery", Apply recovery and Concurrency).

Two kinds of leftover are settled, each only when the proposal's lease has expired (a live lease
means a process is working on it) and never under ``--dry-run`` (the callers decide):

* a ``drafting`` proposal (a first draft whose process died);
* a proposal that is not ``drafting`` with an open ``edit`` run (a revision whose process died).
  A ``ready`` or ``no_change`` proposal keeps its state; any other state (the row moved on while
  the run's status could not be read) only has the run closed.

Every step goes through ``leases.acquire`` (a takeover is a compare-and-set on the old token),
and every write is fenced on that lease, so two recoverers never both write and a holder that
comes back writes nothing. The session is found only by the id stored on the row (never by a
label lookup) and is touched only after ``status`` shows the labels ``owner=self-improve`` and
``proposal=<id>`` and the same session id: a mismatch fails the row ``runner_lost`` and touches
nothing. A run that is live is stopped first (``stop <id> --grace 5s``, the exact id). Then:

* a first draft whose run finished ``done`` is validated and stored (``artifact.judge``) against
  a ``Basis`` and an ``Identity`` rebuilt from the row, the run's stored token and staged target
  hash (``runs.target_sha256``) and the target as it is now: bytes that no longer hash to the
  staged value make the proposal ``stale`` (the staged bytes are gone, so the edit rules cannot
  be replayed; a run recorded before migration 5 has no staged hash and is ``runner_lost``); any
  other end is ``failed`` with ``runner_lost``. A session of ours that is live on another run than
  the recorded one is left alone (the row stays for the next command);
* an open edit run of a ``ready`` or ``no_change`` proposal whose session finished ``done`` is
  validated like a draft (``artifact.judge`` with ``prefix="revise"`` and the run's own token and
  staged target hash) and stored with ``revise.store_revision`` in one transaction with the close
  of the run record: the new edit, ``stale``, or (any other validation failure) the proposal
  unchanged with ``last_revision_error`` holding the failure's reason. Any other end leaves the
  proposal as it was with ``last_revision_error`` ``runner_lost`` (a run claude-session never
  allocated is taken back). The live path closes a ``done`` run before it validates, so a
  ``done`` edit run that is closed with a frozen artifact but whose revision was never stored
  (``revision`` below the run, no error for that run) is recovered the same way. A run of a
  proposal in any other state is only closed.

A first draft that has no stored session id (the process died before ``start`` returned or
before the id was stored) is ``failed`` ``runner_lost``: the orphan session, if any, is a
documented residual risk (no label lookup). A ``status`` that cannot be read (a timeout, exit 1)
leaves the row for the next command, and the other rows of the pass are left too (no further
``status`` call). Recovery runs no self-improve hook (claude-session's own configured
post-state-change hooks may run inside ``stop`` and ``forget --purge``), writes the
``proposal_state`` log record of a state it enters and forgets the session of a row that leaves
``drafting`` for any state but ``ready`` or ``no_change`` (best effort; ``prune`` retries and
counts what recovery forgot).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import (
    apply,
    artifact,
    config,
    csdocs,
    gateway,
    leases,
    parse,
    proposals,
    resolve,
    retention,
    revise,
    session,
    sessioncleanup,
    targets,
)
from .errors import CliError
from .proposals import Proposal
from .statedir import StateDir
from .store import Store, format_ts, lease_is_live

KEEP_SESSION = ("ready", "no_change")


@dataclass(frozen=True)
class RunRow:
    number: int
    run_token: str | None
    target_sha256: str | None
    closed: bool = False


def _candidates(db: Store) -> list[tuple[str, str]]:
    with db.read() as conn:
        found = conn.execute(
            "SELECT id, 'draft' FROM proposals WHERE state = 'drafting'"
            " UNION ALL SELECT DISTINCT p.id, 'edit' FROM proposals p"
            " JOIN runs r ON r.proposal_id = p.id"
            " WHERE p.state <> 'drafting' AND r.kind = 'edit' AND r.state = ?"
            " UNION SELECT p.id, 'edit' FROM proposals p"
            " JOIN runs r ON r.proposal_id = p.id AND r.run_number = p.runs"
            " WHERE p.state IN ('ready', 'no_change') AND r.kind = 'edit' AND r.state <> ?"
            " AND r.outcome = 'done' AND r.artifact_sha256 IS NOT NULL"
            " AND p.revision < r.run_number"
            " AND CASE WHEN json_valid(p.last_revision_error)"
            " THEN COALESCE(json_extract(p.last_revision_error, '$.run'), 0) ELSE 0 END"
            " <> r.run_number"
            " ORDER BY 1",
            (proposals.RUN_OPEN, proposals.RUN_OPEN),
        ).fetchall()
    return [(r[0], r[1]) for r in found]


def _run_row(
    conn: sqlite3.Connection, proposal_id: str, kind: str, *, unsettled: bool
) -> RunRow | None:
    sql = (
        "SELECT run_number, run_token, target_sha256, state FROM runs"
        " WHERE proposal_id = ? AND kind = ?"
    )
    if unsettled:
        # an unsettled run: open, or the proposal's latest run closed ``done`` with a frozen
        # artifact (its revision may never have been stored)
        sql += (
            " AND (state = ? OR (outcome = 'done' AND artifact_sha256 IS NOT NULL"
            " AND run_number = (SELECT runs FROM proposals WHERE id = ?)))"
        )
    sql += " ORDER BY run_number DESC LIMIT 1"
    params: tuple[Any, ...] = (proposal_id, kind)
    if unsettled:
        params += (proposals.RUN_OPEN, proposal_id)
    found = conn.execute(sql, params).fetchone()
    if found is None:
        return None
    return RunRow(found[0], found[1], found[2], found[3] != proposals.RUN_OPEN)


def recover_all(
    db: Store,
    state: StateDir,
    cfg: config.Config,
    *,
    between: Callable[[], bool] | None = None,
) -> apply.Recovery:
    """Apply recovery, then the recovery of drafting sessions, as one report. ``between`` is
    called before each session row (``prune`` renews its lease there) and returns ``False`` to
    stop."""
    report = apply.recover(db, state)
    recover_sessions(db, cfg, report, between)
    return report


class _Beat(session._Heartbeat):
    """The heartbeat of one row: renews the proposal's lease and, when ``outer`` is given, the
    prune lease (``False`` from it is a lost lease). Called before each call to claude-session and
    about every 30 s inside one. ``status_failed`` is set when a ``status`` could not be read."""

    def __init__(self, db: Store, lease: leases.Lease, outer: Callable[[], bool] | None) -> None:
        super().__init__(db, lease)
        self.outer = outer
        self.status_failed = False

    def __call__(self) -> None:
        super().__call__()
        if self.outer is not None and not self.outer():
            raise session.LeaseLost


def recover_sessions(
    db: Store,
    cfg: config.Config,
    report: apply.Recovery,
    between: Callable[[], bool] | None = None,
) -> None:
    status_down = False  # one ``status`` failed this pass: the others are not asked
    for pid, kind in _candidates(db):
        if between is not None and not between():
            return
        if status_down:
            report.pending += 1
            continue
        try:
            lease = leases.acquire(db, pid)
        except CliError as exc:
            if exc.details.get("reason") != "already_running":
                raise
            report.pending += 1  # a live lease: its holder is working on it
            continue
        beat = _Beat(db, lease, between)
        try:
            entry = _recover_one(db, cfg, pid, kind, lease, report, beat)
        except session.LeaseLost:
            continue  # taken over: the new holder's to settle
        except CliError as exc:
            if exc.details.get("reason") not in ("already_running", "not_ready"):
                raise
            continue  # another process won the compare-and-set
        except (ValueError, OSError, sqlite3.Error):
            report.draft_stuck += 1
            continue
        finally:
            status_down = status_down or beat.status_failed
            leases.release(db, lease)
        if entry is not None:
            report.recovered.append(entry)


def _entry(proposal_id: str, kind: str, result: str) -> dict[str, object]:
    return {"attempt_id": None, "proposal_id": proposal_id, "kind": kind, "result": result}


def _recover_one(
    db: Store,
    cfg: config.Config,
    pid: str,
    kind: str,
    lease: leases.Lease,
    report: apply.Recovery,
    beat: _Beat,
) -> dict[str, object] | None:
    with db.read() as conn:  # re-read under the lease: another process may have settled it
        p = proposals.get(conn, pid)
        run = _run_row(conn, pid, kind, unsettled=kind == "edit")
    if p is None:
        return None
    if kind == "draft":
        if p.state != "drafting":
            return None
        return _recover_draft(db, cfg, p, run, lease, report, beat)
    if p.state == "drafting" or run is None:
        return None
    return _recover_edit(db, cfg, p, run, lease, report, beat)


# --- reading the session ----------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """What ``status`` showed: ``status`` is the document when the session is ours and readable;
    ``verdict`` says why not (``gone``, ``foreign``, ``invalid``) or ``unknown`` (try later)."""

    status: csdocs.Status | None
    verdict: str


def _look(pid: str, csession_id: str, hb: _Beat) -> Seen:
    hb()
    got = sessioncleanup.read_status(csession_id, heartbeat=hb)
    if isinstance(got, str):
        if got == "unknown":
            hb.status_failed = True
        return Seen(None, got)
    if not sessioncleanup.label_ok(got, pid, csession_id):
        return Seen(None, "foreign")
    return Seen(got, "ours")


def _stop_if_live(pid: str, csession_id: str, run: int, seen: Seen, hb: _Beat) -> Seen:
    """Stop the exact session when its current run is the recorded one and live, then look again.
    Another run's (a later ``current_run``) is never stopped."""
    st = seen.status
    if (
        st is None
        or st.current_run != run
        or st.run != run
        or st.run_state not in csdocs.LIVE_STATES
    ):
        return seen
    hb()
    session.stop_session(csession_id, hb, run)
    return _look(pid, csession_id, hb)


# --- a first draft ----------------------------------------------------------------------------


def _target_bytes(cfg: config.Config, path: str) -> tuple[bytes, str] | None:
    """The target through the no-follow safe open (structural: only the bytes matter), or
    ``None`` when it is gone, a link or refused."""
    try:
        ctx = resolve.build_context(cfg)
        opened = targets.safe_open(path, max_bytes=ctx.max_bytes, roots=ctx.roots, structural=True)
    except (CliError, OSError, targets.PathError):
        return None
    return opened.data, opened.identity.sha256


def _fence(tx: sqlite3.Connection, lease: leases.Lease) -> None:
    """Inside the transaction: the lease must still be this holder's and live, else the write
    that follows is refused (``session.LeaseLost``: the new holder settles the row)."""
    row = tx.execute(
        "SELECT token, expires_at, holder_pid, holder_start FROM leases WHERE object_id = ?",
        (lease.object_id,),
    ).fetchone()
    if (
        row is None
        or row[0] != lease.token
        or not lease_is_live(row[1], row[2], row[3], gateway.now())
    ):
        raise session.LeaseLost


def _close_run(
    tx: sqlite3.Connection,
    pid: str,
    run: RunRow | None,
    lease: leases.Lease,
    st: csdocs.Status | None,
    artifact_sha256: str | None = None,
) -> None:
    """Close the open ``runs`` row with what ``status`` showed, fenced on the lease."""
    _fence(tx, lease)
    if run is None:
        return
    final = st is not None and st.current_run == run.number and st.outcome is not None
    proposals.close_run(
        tx,
        pid,
        run.number,
        state=st.run_state if final and st is not None else "unknown",
        outcome=st.outcome if final and st is not None else None,
        end_reason=st.end_reason if final and st is not None else None,
        artifact_sha256=artifact_sha256,
    )


def _finish_draft(
    db: Store,
    p: Proposal,
    csession_id: str | None,
    owned: bool,
    result: str,
    report: apply.Recovery,
    beat: _Beat,
    kind: str = "draft",
) -> dict[str, object]:
    """After the final state is stored: the log record (for an edit only when the state or the
    revision changed), and the forget of a session that is ours and no longer kept (counted in
    ``report`` for ``prune``). Neither blocks the result."""
    with db.read() as conn:
        after = proposals.get(conn, p.id)
    if after is not None:
        moved = after.state != p.state or after.data["revision"] != p.data["revision"]
        if (kind == "draft" or moved) and not retention.log_entered(after, None, []):
            report.log_failures += 1
        if owned and csession_id is not None and after.state not in KEEP_SESSION:
            try:
                got = sessioncleanup.forget_stored(db, p.id, csession_id, verify=False, tick=beat)
            except Exception:  # noqa: BLE001  (best effort: prune retries)
                got = None
            if got is not None and got.counted:
                report.sessions += 1
                report.session_artifacts += got.artifacts
            if got is not None and got.note is not None:
                report.forget_notes.append(got.note)
    return _entry(p.id, kind, result)


def _runner_lost(
    db: Store,
    p: Proposal,
    run: RunRow | None,
    lease: leases.Lease,
    st: csdocs.Status | None,
    report: apply.Recovery,
    beat: _Beat,
    *,
    owned: bool,
) -> dict[str, object]:
    costs: dict[str, Any] = {}
    if st is not None and st.current_run == (run.number if run else -1):
        if st.cost_usd is not None:
            costs["cost_usd"] = st.cost_usd
        if st.num_turns is not None:
            costs["num_turns"] = st.num_turns
    with db.write() as tx:
        _close_run(tx, p.id, run, lease, st)
        proposals.transition(
            tx, p.id, "draft_failed", lease=lease, reason="runner_lost", fields=costs
        )
    return _finish_draft(db, p, p.data["csession_id"], owned, "runner_lost", report, beat)


def _recover_draft(
    db: Store,
    cfg: config.Config,
    p: Proposal,
    run: RunRow | None,
    lease: leases.Lease,
    report: apply.Recovery,
    beat: _Beat,
) -> dict[str, object] | None:
    csession_id = p.data["csession_id"]
    if (
        csession_id is None
        or run is None
        or csdocs.SESSION_ID_RE.fullmatch(str(csession_id)) is None
    ):
        # died before the session id was stored: nothing to look at (a possible orphan session
        # is the documented residual risk, never found by label)
        return _runner_lost(db, p, run, lease, None, report, beat, owned=False)
    seen = _look(p.id, csession_id, beat)
    if seen.verdict == "unknown":
        report.pending += 1
        return None
    if seen.status is None:  # gone, not ours, or not readable: touch nothing
        return _runner_lost(db, p, run, lease, None, report, beat, owned=False)
    seen = _stop_if_live(p.id, csession_id, run.number, seen, beat)
    st = seen.status
    if seen.verdict == "unknown" or (
        st is not None and (st.run_state in csdocs.LIVE_STATES or st.state in csdocs.LIVE_STATES)
    ):
        # the run did not end, or the session is live on another run than the recorded one (not
        # ours to stop): the row stays for the next command, nothing is failed or forgotten
        report.pending += 1
        return None
    if st is None:
        return _runner_lost(db, p, run, lease, None, report, beat, owned=False)
    done = session.status_report(
        st,
        csession_id=csession_id,
        run=run.number,
        sandbox_required=cfg.get("draft.sandbox") == "required",
    )
    if done is None or run.run_token is None or run.target_sha256 is None or p.target_path is None:
        return _runner_lost(db, p, run, lease, st, report, beat, owned=True)
    return _validate(db, cfg, p, run, lease, st, done, report, beat)


def _judge(
    cfg: config.Config,
    p: Proposal,
    run: RunRow,
    st: csdocs.Status,
    done: csdocs.Report,
    *,
    revision: int = artifact.REVISION,
    prefix: str = "draft",
) -> tuple[artifact.Validated | artifact.Failure, session.Collected]:
    """The validation a live call made, rebuilt from the stored row and the run's own token and
    staged target hash. ``revision`` and ``prefix`` select the first draft or an edit run."""
    assert run.run_token is not None and run.target_sha256 is not None and p.target_path
    frozen = None if done.implicit else done.artifact
    collected = session.Collected(
        st.csession_id, st.csession_dir, run.number, run.run_token, frozen,
        st.end_reason or "normal", st.cost_usd, st.num_turns, implicit=frozen is None,
    )  # fmt: skip
    found: artifact.Validated | artifact.Failure
    now = _target_bytes(cfg, p.target_path)
    if collected.implicit:
        found = artifact.Failure("no_artifact")
    elif now is None or now[1] != run.target_sha256:
        found = artifact.Failure("stale")  # the staged bytes are gone: the edit cannot be replayed
    else:
        basis = artifact.Basis(
            cfg,
            (config.DEFAULT_SKILL, str(cfg.get("draft.skill"))),
            now[0],
            p.target_path,
            str(p.data["tier"]),
            p.id,
            parse.ParseBudget(),
        )
        found = artifact.judge(
            basis,
            artifact.Identity(p.id, run.run_token, run.target_sha256),
            collected,
            revision=revision,
            prefix=prefix,
        )
    return found, collected


def _validate(
    db: Store,
    cfg: config.Config,
    p: Proposal,
    run: RunRow,
    lease: leases.Lease,
    st: csdocs.Status,
    done: csdocs.Report,
    report: apply.Recovery,
    beat: _Beat,
) -> dict[str, object]:
    found, collected = _judge(cfg, p, run, st, done)
    frozen = collected.artifact
    with db.write() as tx:
        _close_run(tx, p.id, run, lease, st, None if frozen is None else frozen.sha256)
    artifact.store_result(db, lease, p.id, found, collected)
    if isinstance(found, artifact.Validated):
        result = "ready" if found.event == "draft_ready" else "no_change"
    else:
        result = "stale" if found.reason == "stale" else "failed"
    return _finish_draft(db, p, st.csession_id, True, result, report, beat)


# --- an open edit run -------------------------------------------------------------------------


def _recover_edit(
    db: Store,
    cfg: config.Config,
    p: Proposal,
    run: RunRow,
    lease: leases.Lease,
    report: apply.Recovery,
    beat: _Beat,
) -> dict[str, object] | None:
    keep = p.state in KEEP_SESSION  # else the row moved on: only the run is closed
    if run.closed and not _unstored(p, run):
        return None  # a closed run is recovered only when its revision was never stored
    csession_id = p.data["csession_id"]
    if csession_id is None or csdocs.SESSION_ID_RE.fullmatch(str(csession_id)) is None:
        return _edit_lost(db, p, run, lease, None, keep=keep)
    seen = _look(p.id, csession_id, beat)
    if seen.verdict == "unknown":
        report.pending += 1
        return None
    if seen.status is None:
        return _edit_lost(db, p, run, lease, None, keep=keep)
    seen = _stop_if_live(p.id, csession_id, run.number, seen, beat)
    st = seen.status
    if seen.verdict == "unknown" or (
        st is not None and st.current_run == run.number and st.run_state in csdocs.LIVE_STATES
    ):
        report.pending += 1
        return None
    if keep and st is not None and st.current_run < run.number:
        # claude-session never allocated this run: take it back as the live path does
        with db.write() as tx:
            proposals.unrecord_run(tx, p.id, run.number, lease=lease)
        return _entry(p.id, "edit", "runner_lost")
    if keep and st is not None and run.run_token and run.target_sha256 and p.target_path:
        done = session.status_report(
            st,
            csession_id=str(csession_id),
            run=run.number,
            sandbox_required=cfg.get("draft.sandbox") == "required",
        )
        if done is not None:
            return _validate_edit(db, cfg, p, run, lease, st, done, report, beat)
    return _edit_lost(db, p, run, lease, st, keep=keep)


def _unstored(p: Proposal, run: RunRow) -> bool:
    """A closed ``done`` edit run whose revision was never stored: the revision is below the run
    and the row carries no failure for that run."""
    error = p.data["last_revision_error"]
    failed_run = None
    if error is not None:
        try:
            failed_run = json.loads(error).get("run")
        except (TypeError, ValueError, AttributeError, RecursionError):
            failed_run = None
    return p.state in KEEP_SESSION and p.data["revision"] < run.number and failed_run != run.number


def _validate_edit(
    db: Store,
    cfg: config.Config,
    p: Proposal,
    run: RunRow,
    lease: leases.Lease,
    st: csdocs.Status,
    done: csdocs.Report,
    report: apply.Recovery,
    beat: _Beat,
) -> dict[str, object]:
    """A finished ``done`` edit run: validated as the live path does (``prefix="revise"``) and
    stored by ``revise.store_revision`` together with the close of the run record, in one
    transaction fenced on the lease. The tier and the context warnings are the stored ones (the
    staged files are gone)."""
    found, collected = _judge(cfg, p, run, st, done, revision=run.number, prefix="revise")
    frozen = collected.artifact
    try:
        warnings = proposals.stored_context_warnings(p)
    except CliError:
        warnings = ()  # a damaged column must not abort the pass: the revision is still stored
    revise.store_revision(
        db,
        lease,
        p.id,
        found,
        collected,
        run.number,
        tier=str(p.data["tier"]),
        warnings=warnings,
        also=lambda tx: _close_run(
            tx, p.id, run, lease, st, None if frozen is None else frozen.sha256
        ),
    )
    if isinstance(found, artifact.Validated):
        result = "ready" if found.event == "revise_ready" else "no_change"
    else:
        result = "stale" if found.reason == "stale" else "failed"
    return _finish_draft(db, p, st.csession_id, True, result, report, beat, "edit")


def _frozen_sha256(st: csdocs.Status | None, run: RunRow) -> str | None:
    """The hash of the artifact a finished ``done`` run froze (kept on its row), if ``status``
    shows one for this run."""
    if st is None or st.current_run != run.number or st.run != run.number or st.outcome != "done":
        return None
    report = st.report
    if report is None or report.status != "done" or report.implicit or report.artifact is None:
        return None
    return report.artifact.sha256


def _edit_lost(
    db: Store,
    p: Proposal,
    run: RunRow,
    lease: leases.Lease,
    st: csdocs.Status | None,
    *,
    keep: bool,
) -> dict[str, object]:
    error = {"reason": "runner_lost", "run": run.number, "at": format_ts(gateway.now())}
    with db.write() as tx:
        _close_run(tx, p.id, run, lease, st, _frozen_sha256(st, run))
        if keep:
            proposals.note_revision_error(tx, p.id, error, lease=lease)
    return _entry(p.id, "edit", "runner_lost")


__all__ = ["recover_all", "recover_sessions"]
