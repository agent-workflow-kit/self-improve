"""Forget the draft sessions of closed proposals and remove the leftover files of finished runs
(docs/interface.md, Draft launch item 11, Retention and prune).

A draft session is kept only while its proposal is ``ready`` or ``no_change``. Every other state
entry forgets it (``claude-session forget <id> --purge``), best effort: a failed call never
blocks a result and ``prune`` retries it. What is already done is recorded in ``session_cleanup``
(one row per proposal), so a retry never repeats a finished forget and never loops:

* exit 10 is "already forgotten" (a retry after ``purged: false``, or another process forgot it);
* ``purged: false`` (exit 12) leaves the session forgotten: claude-session's own ``reconcile``
  deletes the directories, so it is recorded as done, never retried;
* a failed or timed-out call, a live session (exit 20) and an unreadable answer are retried.

Before it forgets a session read back from the store, the tool checks ownership: ``status`` must
name the same id and carry the labels ``owner=self-improve`` and ``proposal=<id>``. A mismatch
touches nothing (recorded ``refused``); a session claude-session no longer knows is ``gone``.

``sweep_run_files`` removes, for ``prune``, the staged inputs, prompt and outcome files a crash
left behind, only for runs that cannot be running: a proposal that is not ``drafting``, has no
live lease and no ``applies`` row, and a run whose ``runs`` row is not open. Names are read
below private directories opened without following a link; only regular files named like the
files staging writes are removed.
"""

from __future__ import annotations

import re
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from . import csdocs, gateway, leases, proposals, session
from .statedir import StateDir
from .store import Store, format_ts

OWNER_LABEL = "owner=self-improve"
CLOSED_FOR_SESSIONS = ("refused", "rejected", "failed", "stale", "undone", "applied")
"""States that keep no draft session (``ready``, ``no_change`` keep it; ``unresolved`` has none;
``drafting`` is recovery's)."""
_PROPOSAL_ID = re.compile(r"sp-[a-z0-9]{8}", re.ASCII)
_RUN_DIR = re.compile(r"[1-9][0-9]{0,3}", re.ASCII)
_PROMPT_FILE = re.compile(r"run-([1-9][0-9]{0,3})\.md", re.ASCII)
_STAGED_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)

Ownership = str
"""``ours``, ``gone``, ``foreign`` or ``unknown`` (``status`` could not be read: try later)."""


def label_ok(status: csdocs.Status, proposal_id: str, csession_id: str) -> bool:
    """The label sanity check: the session is this proposal's own (never by label lookup)."""
    return (
        status.csession_id == csession_id
        and OWNER_LABEL in status.labels
        and f"proposal={proposal_id}" in status.labels
    )


def read_status(
    csession_id: str, *, run: int | None = None, heartbeat: session._Heartbeat | None = None
) -> csdocs.Status | str:
    """``status <id> --json``: the parsed document, or ``"gone"`` (exit 10), ``"unknown"`` (a
    failed or timed-out call: retry later) or ``"invalid"`` (exit 0 with a document that does not
    match the pinned schema)."""
    argv = [session.PROGRAM, "status", csession_id]
    if run is not None:
        argv += ["--run", str(run)]
    argv.append("--json")
    if heartbeat is not None:
        result = session._call(argv, session.STATUS_TIMEOUT, heartbeat)
    else:
        result = gateway.run(
            argv, timeout=session.STATUS_TIMEOUT, max_output=session.MAX_CALL_OUTPUT
        )
    if result.returncode == 10 and not result.timed_out and not result.truncated:
        return "gone"
    if result.returncode != 0 or result.timed_out or result.truncated:
        return "unknown"
    try:
        return csdocs.parse_status(result.stdout)
    except csdocs.DocError:
        return "invalid"


def ownership(proposal_id: str, csession_id: str) -> Ownership:
    got = read_status(csession_id)
    if isinstance(got, str):
        return {"gone": "gone", "unknown": "unknown", "invalid": "foreign"}[got]
    return "ours" if label_ok(got, proposal_id, csession_id) else "foreign"


# --- recording --------------------------------------------------------------------------------


def record(db: Store, proposal_id: str, csession_id: str, result: str) -> None:
    """Remember that this proposal's session is done with (the first record stays)."""
    try:
        with db.write() as tx:
            tx.execute(
                "INSERT INTO session_cleanup (proposal_id, csession_id, result, done_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (proposal_id) DO NOTHING",
                (proposal_id, csession_id, result, format_ts(gateway.now())),
            )
    except sqlite3.IntegrityError:  # the row was deleted meanwhile: nothing to remember
        return


@dataclass
class Forgot:
    """What one forget did. ``result`` is ``None`` when it must be retried."""

    result: str | None = None
    artifacts: int = 0
    note: str | None = None

    @property
    def counted(self) -> bool:
        """A session this call forgot (not one that was already gone or refused)."""
        return self.result in ("purged", "unpurged")


def _artifact_count(db: Store, proposal_id: str) -> int:
    with db.read() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM runs WHERE proposal_id = ? AND artifact_sha256 IS NOT NULL",
                (proposal_id,),
            ).fetchone()[0]
        )


def forget_stored(db: Store, proposal_id: str, csession_id: str, *, verify: bool = True) -> Forgot:
    """Forget the session stored for ``proposal_id`` and record it. ``verify`` runs the
    ownership check first (every session read back from the store; the live path of a draft
    that was just run passes ``False``). Never raises for a failed call."""
    if verify:
        found = ownership(proposal_id, csession_id)
        if found == "unknown":
            return Forgot()
        if found == "gone":
            record(db, proposal_id, csession_id, "gone")
            return Forgot("gone")
        if found == "foreign":
            record(db, proposal_id, csession_id, "refused")
            return Forgot(
                "refused",
                note=f"warning: the session stored for {proposal_id} is not its own: not touched",
            )
    outcome = session.forget_session(csession_id)
    if outcome not in session.DONE_FORGET:
        return Forgot()
    record(db, proposal_id, csession_id, outcome)
    artifacts = _artifact_count(db, proposal_id) if outcome == "purged" else 0
    note = None
    if outcome == "unpurged":
        note = (
            f"note: the session of {proposal_id} is forgotten; claude-session removes its"
            " directories at its own retention"
        )
    return Forgot(outcome, artifacts, note)


def forget_after_state_entry(db: Store, proposal: proposals.Proposal) -> None:
    """``reject`` and ``accept`` step 15: forget the session of a proposal that just entered a
    state that keeps none. Best effort; ``prune`` retries a failure."""
    csession_id = proposal.data["csession_id"]
    if csession_id is None or proposal.state not in CLOSED_FOR_SESSIONS:
        return
    try:
        forget_stored(db, proposal.id, csession_id)
    except Exception:  # noqa: BLE001  (never blocks the result)
        return


# --- the prune sweep --------------------------------------------------------------------------


@dataclass
class Sweep:
    sessions: int = 0
    session_artifacts: int = 0
    pending: set[str] = field(default_factory=set)
    """Proposals whose forget failed (or could not be tried) and is retried next time."""
    notes: list[str] = field(default_factory=list)
    stopped: bool = False
    """The prune lease was lost part-way: the caller stops."""


def candidates(db: Store, now: datetime) -> list[tuple[str, str]]:
    """``(proposal id, session id)`` of closed proposals whose session is not yet done with.

    A proposal with a live lease or an ``applies`` row is left out."""
    marks = ",".join("?" * len(CLOSED_FOR_SESSIONS))
    with db.read() as conn:
        found = conn.execute(
            f"SELECT id, csession_id FROM proposals AS p WHERE csession_id IS NOT NULL"
            f" AND state IN ({marks})"
            " AND NOT EXISTS (SELECT 1 FROM session_cleanup c WHERE c.proposal_id = p.id)"
            " AND NOT EXISTS (SELECT 1 FROM applies a WHERE a.proposal_id = p.id) ORDER BY id",
            CLOSED_FOR_SESSIONS,
        ).fetchall()
        return [
            (pid, sid)
            for pid, sid in found
            if csdocs.SESSION_ID_RE.fullmatch(str(sid)) is not None
            and not leases.is_live_in(conn, pid, now)
        ]


def count_candidates(db: Store, now: datetime) -> tuple[int, int]:
    """``--dry-run``: ``(sessions, session_artifacts)`` a run would forget (nothing is called)."""
    found = candidates(db, now)
    artifacts = sum(_artifact_count(db, pid) for pid, _ in found)
    return len(found), artifacts


def sweep_sessions(db: Store, renew: Callable[[], bool]) -> Sweep:
    """Forget the sessions of closed proposals (``prune``). ``renew`` extends the prune lease
    before each session and returns ``False`` when it was taken over."""
    out = Sweep()
    for pid, sid in candidates(db, gateway.now()):
        if not renew():
            out.stopped = True
            return out
        with db.read() as conn:  # taken after the list was read: a lease or an apply wins
            if leases.is_live_in(conn, pid, gateway.now()):
                continue
        try:
            got = forget_stored(db, pid, sid)
        except Exception:  # noqa: BLE001  (best effort: retried next time)
            out.pending.add(pid)
            continue
        if got.result is None:
            out.pending.add(pid)
            continue
        if got.counted:
            out.sessions += 1
            out.session_artifacts += got.artifacts
        if got.note is not None:
            out.notes.append(got.note)
    return out


# --- leftover per-run files -------------------------------------------------------------------


def _idle_runs(conn: sqlite3.Connection, proposal_id: str, now: datetime) -> set[int] | None:
    """The run numbers that are still open, or ``None`` when nothing of this proposal may be
    touched (``drafting``, a live lease, an ``applies`` row)."""
    row = conn.execute("SELECT state FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if row is not None and row[0] == "drafting":
        return None
    if conn.execute("SELECT 1 FROM applies WHERE proposal_id = ?", (proposal_id,)).fetchone():
        return None
    if leases.is_live_in(conn, proposal_id, now):
        return None
    return {
        int(r[0])
        for r in conn.execute(
            "SELECT run_number FROM runs WHERE proposal_id = ? AND state = ?",
            (proposal_id, proposals.RUN_OPEN),
        )
    }


def _remove_files(dir_fd: int) -> tuple[int, bool]:
    """Unlink the staged regular files directly in ``dir_fd``. ``(removed, left_something)``."""
    removed, left = 0, False
    for name in gateway.list_dir_at(dir_fd):
        try:
            info = gateway.lstat_at(dir_fd, name)
        except OSError:
            left = True
            continue
        if not stat.S_ISREG(info.st_mode) or _STAGED_FILE.fullmatch(name) is None:
            left = True
            continue
        gateway.unlink_at(dir_fd, name)
        removed += 1
    return removed, left


def _sweep_inputs(db: Store, root: int, now: datetime, out: list[int], flags: list[bool]) -> None:
    try:
        top = gateway.open_private_dir_at(root, "inputs")
    except OSError:
        return
    try:
        for pid in gateway.list_dir_at(top):
            if _PROPOSAL_ID.fullmatch(pid) is None:
                continue
            with db.read() as conn:
                open_runs = _idle_runs(conn, pid, now)
            if open_runs is None:
                continue
            try:
                mine = gateway.open_private_dir_at(top, pid)
            except OSError:
                flags.append(True)
                continue
            try:
                for run in gateway.list_dir_at(mine):
                    if _RUN_DIR.fullmatch(run) is None or int(run) in open_runs:
                        continue
                    try:
                        run_fd = gateway.open_private_dir_at(mine, run)
                    except OSError:
                        flags.append(True)
                        continue
                    try:
                        count, left = _remove_files(run_fd)
                    finally:
                        gateway.close_fd(run_fd)
                    out.append(count)
                    if left or not gateway.rmdir_at(mine, run):
                        flags.append(True)
            finally:
                gateway.close_fd(mine)
            gateway.rmdir_at(top, pid)
    finally:
        gateway.close_fd(top)


def _sweep_prompts(db: Store, root: int, now: datetime, out: list[int], flags: list[bool]) -> None:
    try:
        top = gateway.open_private_dir_at(root, "prompts")
    except OSError:
        return
    try:
        for pid in gateway.list_dir_at(top):
            if _PROPOSAL_ID.fullmatch(pid) is None:
                continue
            with db.read() as conn:
                open_runs = _idle_runs(conn, pid, now)
            if open_runs is None:
                continue
            try:
                mine = gateway.open_private_dir_at(top, pid)
            except OSError:
                flags.append(True)
                continue
            try:
                for name in gateway.list_dir_at(mine):
                    found = _PROMPT_FILE.fullmatch(name)
                    if found is None or int(found.group(1)) in open_runs:
                        continue
                    if stat.S_ISREG(gateway.lstat_at(mine, name).st_mode):
                        gateway.unlink_at(mine, name)
                        out.append(1)
                    else:
                        flags.append(True)
            finally:
                gateway.close_fd(mine)
            gateway.rmdir_at(top, pid)
    finally:
        gateway.close_fd(top)


def _sweep_outcomes(db: Store, root: int, now: datetime, out: list[int], flags: list[bool]) -> None:
    try:
        top = gateway.open_private_dir_at(root, session.OUTCOME_DIR)
    except OSError:
        return
    try:
        for name in gateway.list_dir_at(top):
            pid, dot, ext = name.partition(".")
            if _PROPOSAL_ID.fullmatch(pid) is None or (dot, ext) != (".", "json"):
                continue
            with db.read() as conn:
                open_runs = _idle_runs(conn, pid, now)
            if open_runs is None or open_runs:
                continue
            if stat.S_ISREG(gateway.lstat_at(top, name).st_mode):
                gateway.unlink_at(top, name)
                out.append(1)
            else:
                flags.append(True)
    finally:
        gateway.close_fd(top)


def sweep_run_files(db: Store, state: StateDir) -> tuple[int, bool]:
    """Leftover staged files of runs that cannot be running: ``(files removed, a leftover that
    could not be removed)``. ``--dry-run`` does not count them."""
    now = gateway.now()
    counts: list[int] = []
    flags: list[bool] = []
    try:
        root = gateway.open_private_dir(str(state.root))
    except OSError:
        return 0, False
    try:
        for step in (_sweep_inputs, _sweep_prompts, _sweep_outcomes):
            try:
                step(db, root, now, counts, flags)
            except OSError:
                flags.append(True)
    finally:
        gateway.close_fd(root)
    return sum(counts), bool(flags)


__all__ = [
    "CLOSED_FOR_SESSIONS",
    "Forgot",
    "Sweep",
    "candidates",
    "count_candidates",
    "forget_after_state_entry",
    "forget_stored",
    "label_ok",
    "ownership",
    "read_status",
    "record",
    "sweep_run_files",
    "sweep_sessions",
]
