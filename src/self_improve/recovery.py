"""Recovery of drafting sessions by the stored session id (docs/interface.md, Draft launch item
12, Apply recovery and Concurrency).

Two kinds of leftover are settled, each only when the proposal's lease has expired (a live lease
means a process is working on it) and never under ``--dry-run`` (the callers decide):

* a ``drafting`` proposal (a first draft whose process died);
* a ``ready`` or ``no_change`` proposal with an open ``edit`` run (a revision whose process died).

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
  be replayed); any other end is ``failed`` with ``runner_lost``;
* an open edit run is closed and the proposal stays as it was with ``last_revision_error``
  ``runner_lost`` (a run claude-session never allocated is taken back).
  TODO(#32): validate a finished ``done`` edit run and store the revision (issue #31's success
  rule) instead of discarding it.

A first draft that has no stored session id (the process died before ``start`` returned or
before the id was stored) is ``failed`` ``runner_lost``: the orphan session, if any, is a
documented residual risk (no label lookup). A ``status`` that cannot be read (a timeout, exit 1)
leaves the row for the next command. Recovery fires no hook, writes the ``proposal_state`` log
record of a state it enters and forgets the session of a row that leaves ``drafting`` for any
state but ``ready`` or ``no_change`` (best effort; ``prune`` retries).
"""

from __future__ import annotations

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
    session,
    sessioncleanup,
    targets,
)
from .errors import CliError
from .proposals import Proposal
from .statedir import StateDir
from .store import Store, format_ts

KEEP_SESSION = ("ready", "no_change")


@dataclass(frozen=True)
class RunRow:
    number: int
    run_token: str | None
    target_sha256: str | None


def _candidates(db: Store) -> list[tuple[str, str]]:
    with db.read() as conn:
        found = conn.execute(
            "SELECT id, 'draft' FROM proposals WHERE state = 'drafting'"
            " UNION ALL SELECT DISTINCT p.id, 'edit' FROM proposals p"
            " JOIN runs r ON r.proposal_id = p.id"
            " WHERE p.state IN ('ready', 'no_change') AND r.kind = 'edit' AND r.state = ?"
            " ORDER BY 1",
            (proposals.RUN_OPEN,),
        ).fetchall()
    return [(r[0], r[1]) for r in found]


def _run_row(
    conn: sqlite3.Connection, proposal_id: str, kind: str, *, open_only: bool
) -> RunRow | None:
    sql = "SELECT run_number, run_token, target_sha256 FROM runs WHERE proposal_id = ? AND kind = ?"
    if open_only:
        sql += " AND state = ?"
    sql += " ORDER BY run_number DESC LIMIT 1"
    params: tuple[Any, ...] = (proposal_id, kind) + ((proposals.RUN_OPEN,) if open_only else ())
    found = conn.execute(sql, params).fetchone()
    return None if found is None else RunRow(found[0], found[1], found[2])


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


def recover_sessions(
    db: Store,
    cfg: config.Config,
    report: apply.Recovery,
    between: Callable[[], bool] | None = None,
) -> None:
    for pid, kind in _candidates(db):
        if between is not None and not between():
            return
        try:
            lease = leases.acquire(db, pid)
        except CliError as exc:
            if exc.details.get("reason") != "already_running":
                raise
            report.pending += 1  # a live lease: its holder is working on it
            continue
        try:
            entry = _recover_one(db, cfg, pid, kind, lease, report)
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
) -> dict[str, object] | None:
    with db.read() as conn:  # re-read under the lease: another process may have settled it
        p = proposals.get(conn, pid)
        run = _run_row(conn, pid, kind, open_only=kind == "edit")
    if p is None:
        return None
    if kind == "draft":
        if p.state != "drafting":
            return None
        return _recover_draft(db, cfg, p, run, lease, report)
    if p.state not in KEEP_SESSION or run is None:
        return None
    return _recover_edit(db, p, run, lease, report)


# --- reading the session ----------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """What ``status`` showed: ``status`` is the document when the session is ours and readable;
    ``verdict`` says why not (``gone``, ``foreign``, ``invalid``) or ``unknown`` (try later)."""

    status: csdocs.Status | None
    verdict: str


def _look(pid: str, csession_id: str, hb: session._Heartbeat) -> Seen:
    got = sessioncleanup.read_status(csession_id, heartbeat=hb)
    if isinstance(got, str):
        return Seen(None, got)
    if not sessioncleanup.label_ok(got, pid, csession_id):
        return Seen(None, "foreign")
    return Seen(got, "ours")


def _stop_if_live(pid: str, csession_id: str, run: int, seen: Seen, hb: session._Heartbeat) -> Seen:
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
    session.stop_session(csession_id, hb)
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


def _close_run(
    tx: sqlite3.Connection,
    pid: str,
    run: RunRow | None,
    st: csdocs.Status | None,
    artifact_sha256: str | None = None,
) -> None:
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
    db: Store, p: Proposal, csession_id: str | None, owned: bool, result: str
) -> dict[str, object]:
    """After the final state is stored: the log record, and the forget of a session that is ours
    and no longer kept. Neither blocks the result."""
    with db.read() as conn:
        after = proposals.get(conn, p.id)
    if after is not None:
        retention.log_entered(after, None, [])
        if owned and csession_id is not None and after.state not in KEEP_SESSION:
            try:
                sessioncleanup.forget_stored(db, p.id, csession_id, verify=False)
            except Exception:  # noqa: BLE001  (best effort: prune retries)
                pass
    return _entry(p.id, "draft", result)


def _runner_lost(
    db: Store,
    p: Proposal,
    run: RunRow | None,
    lease: leases.Lease,
    st: csdocs.Status | None,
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
        _close_run(tx, p.id, run, st)
        proposals.transition(
            tx, p.id, "draft_failed", lease=lease, reason="runner_lost", fields=costs
        )
    return _finish_draft(db, p, p.data["csession_id"], owned, "runner_lost")


def _recover_draft(
    db: Store,
    cfg: config.Config,
    p: Proposal,
    run: RunRow | None,
    lease: leases.Lease,
    report: apply.Recovery,
) -> dict[str, object] | None:
    csession_id = p.data["csession_id"]
    if (
        csession_id is None
        or run is None
        or csdocs.SESSION_ID_RE.fullmatch(str(csession_id)) is None
    ):
        # died before the session id was stored: nothing to look at (a possible orphan session
        # is the documented residual risk, never found by label)
        return _runner_lost(db, p, run, lease, None, owned=False)
    hb = session._Heartbeat(db, lease)
    seen = _look(p.id, csession_id, hb)
    if seen.verdict == "unknown":
        report.pending += 1
        return None
    if seen.status is None:  # gone, not ours, or not readable: touch nothing
        return _runner_lost(db, p, run, lease, None, owned=False)
    seen = _stop_if_live(p.id, csession_id, run.number, seen, hb)
    if seen.verdict == "unknown" or (
        seen.status is not None
        and seen.status.current_run == run.number
        and seen.status.run_state in csdocs.LIVE_STATES
    ):
        report.pending += 1  # the run did not end: the row stays for the next command
        return None
    if seen.status is None:
        return _runner_lost(db, p, run, lease, None, owned=False)
    st = seen.status
    done = session.status_report(
        st,
        csession_id=csession_id,
        run=run.number,
        sandbox_required=cfg.get("draft.sandbox") == "required",
    )
    if done is None or run.run_token is None or run.target_sha256 is None or p.target_path is None:
        return _runner_lost(db, p, run, lease, st, owned=True)
    return _validate(db, cfg, p, run, lease, st, done)


def _validate(
    db: Store,
    cfg: config.Config,
    p: Proposal,
    run: RunRow,
    lease: leases.Lease,
    st: csdocs.Status,
    done: csdocs.Report,
) -> dict[str, object]:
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
            basis, artifact.Identity(p.id, run.run_token, run.target_sha256), collected
        )
    with db.write() as tx:
        _close_run(tx, p.id, run, st, None if frozen is None else frozen.sha256)
    artifact.store_result(db, lease, p.id, found, collected)
    if isinstance(found, artifact.Validated):
        result = "ready" if found.event == "draft_ready" else "no_change"
    else:
        result = "stale" if found.reason == "stale" else "failed"
    return _finish_draft(db, p, st.csession_id, True, result)


# --- an open edit run -------------------------------------------------------------------------


def _recover_edit(
    db: Store, p: Proposal, run: RunRow, lease: leases.Lease, report: apply.Recovery
) -> dict[str, object] | None:
    csession_id = p.data["csession_id"]
    if csession_id is None or csdocs.SESSION_ID_RE.fullmatch(str(csession_id)) is None:
        return _edit_lost(db, p, run, lease, None)
    hb = session._Heartbeat(db, lease)
    seen = _look(p.id, csession_id, hb)
    if seen.verdict == "unknown":
        report.pending += 1
        return None
    if seen.status is None:
        return _edit_lost(db, p, run, lease, None)
    seen = _stop_if_live(p.id, csession_id, run.number, seen, hb)
    st = seen.status
    if seen.verdict == "unknown" or (
        st is not None and st.current_run == run.number and st.run_state in csdocs.LIVE_STATES
    ):
        report.pending += 1
        return None
    if st is not None and st.current_run < run.number:
        # claude-session never allocated this run: take it back as the live path does
        with db.write() as tx:
            proposals.unrecord_run(tx, p.id, run.number, lease=lease)
        return _entry(p.id, "edit", "runner_lost")
    return _edit_lost(db, p, run, lease, st)


def _edit_lost(
    db: Store, p: Proposal, run: RunRow, lease: leases.Lease, st: csdocs.Status | None
) -> dict[str, object]:
    error = {"reason": "runner_lost", "run": run.number, "at": format_ts(gateway.now())}
    with db.write() as tx:
        _close_run(tx, p.id, run, st)
        proposals.note_revision_error(tx, p.id, error, lease=lease)
    return _entry(p.id, "edit", "runner_lost")


__all__ = ["recover_all", "recover_sessions"]
