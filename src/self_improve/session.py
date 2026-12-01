"""Start, adopt and collect a drafting session (docs/interface.md, Draft launch items 7 to 11).

The two entry points are ``run_session(job)``, which the draft step (this module's
``draft_step``, later the scan of issue #29) and ``edit`` (issue #31) call, and the row writers
``fail_draft`` and ``fail_revision`` that store a ``SessionFailure``. ``run_session``:

* first draft: ``claude-session start --json`` with the staged prompt and inputs (one call), the
  session id and run stored on the row (and an open ``runs`` row) before anything else happens,
  then the printed ``argv`` plus ``--outcome-file <state>/outcomes/<proposal_id>.json --json``;
* revision: ``claude-session resume <id> ... --outcome-file ... --json`` (the plan check of item 2
  is the caller's, ``LaunchGate.resume_plan``); the run is recorded before the call;
* every call goes through ``gateway.run`` with its own timeout and output cap and renews the
  proposal's lease every ``leases.RENEW_SECONDS`` while it waits;
* the answer is read by ``csdocs`` (bounded, checked against the pinned schemas) and mapped to a
  ``Collected`` (the run finished ``done`` and passed the sandbox check) or raised as a
  ``SessionFailure`` by the table ``OUTCOME_ROWS`` and ``classify_*``, first match wins. A
  failure carries fixed text only: nothing claude-session prints is ever echoed.

A deadline (``timeout`` plus ``DEADLINE_SLACK``) signals only the process group of the child this
module started (``gateway.run``), waits ``KILL_WAIT`` seconds, then runs ``claude-session stop
<id> --grace 5s`` with the exact id. Any exception or signal (``SignalExit``) while a session id
is stored runs the same ``stop`` before it propagates. The module never kills by name or pattern.

Run numbers: ``Staged.run`` is claude-session's run number (a new session is run 1; an edit is
``runs + 1``). A run that claude-session allocated but refused to launch still counts (it printed
an outcome object); an edit run it refused before allocating (exit 10, 20, 2, ...) is taken back
(``proposals.unrecord_run``) after a ``status`` shows ``current_run`` below it.

Artifact validation (``artifact.py``, issue #27) reads ``Collected.artifact`` (claude-session's
frozen copy) with the staged ``run_token`` and target hash and stores the outcome.
Recovery of a leftover session by the stored id and run is ``recovery.py``; the retry of ``forget
--purge`` is ``sessioncleanup.py`` (``forget_session`` is the one call).
The ``pre-draft`` hook, ``--again`` promotion (inside ``proposals.transition``) and the
``post-attention`` hook-point are the hand-off's (``commands.cmd_propose``), around ``draft_step``.
``scan`` passes a ``Launch`` with the shorter timeout (``min(draft.timeout, time left)``) and a
``tick`` that renews its own lease with every heartbeat (issue #37).
``edit`` (``revise.revise_step``) calls ``run_session`` with ``kind="edit"`` and stores the result.
"""

from __future__ import annotations

import contextlib
import os
import posixpath
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from . import artifact, csdocs, draft, gateway, leases, prepare, proposals, staging
from .errors import CliError
from .statedir import StateDir
from .store import Store, format_ts

PROGRAM = draft.PROGRAM
START_TIMEOUT = 120.0
STATUS_TIMEOUT = 60.0
STOP_TIMEOUT = 60.0
FORGET_TIMEOUT = 60.0
DEADLINE_SLACK = 600.0
"""Seconds added to the run's timeout to get the deadline (interface item 8)."""
KILL_WAIT = 30.0
"""Seconds between the signal to the exec child at the deadline and ``stop``."""
STOP_GRACE = "5s"
MAX_CALL_OUTPUT = csdocs.MAX_DOC_BYTES
OUTCOME_DIR = "outcomes"
PLACEHOLDER_SESSION = "cs-aaaaaaaa"
"""The id a start dry run plans with (claude-session's placeholder, v0.45.2)."""

Kind = Literal["draft", "edit"]


# --- failures ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Failure:
    """One mapped outcome: the stored ``failed`` reason (``None``: nothing is stored, the row is
    unchanged), the error the command exits with and what the ``runs`` row records."""

    reason: str | None
    error: CliError
    note: bool = True
    """An edit stores ``last_revision_error`` (a veto, an escalation and a refusal do not)."""
    state: str = "unknown"
    outcome: str | None = None
    end_reason: str | None = None


class SessionFailure(Exception):
    """``run_session`` ended without a ``done`` run. ``failure`` says what to store and exit."""

    def __init__(self, failure: Failure, *, cost_usd: float | None = None,
                 num_turns: int | None = None) -> None:  # fmt: skip
        super().__init__(failure.error.message)
        self.failure = failure
        self.cost_usd = cost_usd
        self.num_turns = num_turns


class LeaseLost(Exception):
    """A renewal found the proposal's lease taken over: stop without writing."""


@dataclass(frozen=True)
class MapRow:
    """One row of the outcome table for a finished run (the outcome token is the key)."""

    reason: str
    error: str
    ended: bool = False
    """The error is a ``session_ended`` one (``details.outcome``, ``details.proposal_id``)."""
    note: bool = True
    message: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


ESCALATED_MESSAGE = (
    "A claude-session pre-launch hook escalated. Later resumes may need claude-session's "
    "human-only --override-escalation, which this tool never passes: use propose --again."
)
OUTCOME_ROWS: dict[str, MapRow] = {
    # exit 13 in the session phase
    "blocked": MapRow("session_blocked", "needs_human.session_blocked"),
    "needs-input": MapRow("session_needs_input", "needs_human.session_needs_input"),
    # exits 14 to 18 are passed through
    "exited-unreported": MapRow("session_unreported", "session_ended.session_unreported", True),
    "killed": MapRow("session_killed", "session_ended.session_killed", True),
    "timeout": MapRow("session_timeout", "session_ended.session_timeout", True),
    "lost": MapRow("session_lost", "session_ended.session_lost", True),
    "failed": MapRow("session_failed", "session_ended.session_failed", True),
    # launch phase: exit 11 (pre-launch veto), 13 (escalation), 12 (launch failure)
    "vetoed": MapRow(
        "session_not_started",
        "failed.session_not_started",
        note=False,
        details={"outcome": "vetoed"},
    ),  # fmt: skip
    "escalated": MapRow(
        "hook_escalated", "needs_human.hook_escalated", note=False, message=ESCALATED_MESSAGE
    ),  # fmt: skip
    "not-started": MapRow("session_not_started", "failed.session_not_started"),
}
"""Item 10 of the interface, one row per claude-session outcome except ``done``.
``tests/test_session.py`` (``EXEC_ROWS``) restates the table by hand and runs every row end to
end; a change to the interface table needs both changed together."""


def _error(name: str, message: str | None = None, **details: Any) -> CliError:
    return CliError(name, message, **details)


def _failure(
    reason: str | None,
    error: CliError,
    *,
    note: bool = True,
    outcome: csdocs.Outcome | None = None,
) -> Failure:
    return Failure(
        reason,
        error,
        note,
        state=outcome.state if outcome is not None else "unknown",
        outcome=outcome.outcome if outcome is not None else None,
        end_reason=outcome.end_reason if outcome is not None else None,
    )


def claude_session_error(outcome: csdocs.Outcome | None = None) -> Failure:
    return _failure("claude_session_error", _error("failed.claude_session_error"), outcome=outcome)


def not_started(outcome: csdocs.Outcome | None = None) -> Failure:
    return _failure("session_not_started", _error("failed.session_not_started"), outcome=outcome)


def map_outcome(outcome: csdocs.Outcome, proposal_id: str) -> Failure | None:
    """The failure of a finished run's outcome object, or ``None`` for ``done`` (the caller
    validates the artifact). The exit code is the outcome's own (``csdocs`` checked the pair)."""
    if outcome.outcome == "done":
        return None
    row = OUTCOME_ROWS[outcome.outcome]
    details: dict[str, Any] = dict(row.details)
    if row.ended:
        details.update(outcome=outcome.outcome, proposal_id=proposal_id)
    error = _error(row.error, row.message, **details)
    return _failure(row.reason, error, note=row.note, outcome=outcome)


# --- the calls --------------------------------------------------------------------------------


class _Heartbeat:
    """Renews the lease from inside a waiting call (``gateway.run(tick=...)``)."""

    def __init__(
        self, db: Store, lease: leases.Lease, outer: Callable[[], None] | None = None
    ) -> None:
        self.db, self.lease, self.outer = db, lease, outer

    def __call__(self) -> None:
        if leases.renew(self.db, self.lease) is None:
            raise LeaseLost
        if self.outer is not None:
            self.outer()  # the caller's own lease (``scan``'s); raises ``LeaseLost``


def _call(
    argv: list[str],
    timeout: float,
    heartbeat: _Heartbeat,
    *,
    grace: float = gateway.DEFAULT_GRACE,
    env: dict[str, str] | None = None,
) -> gateway.CallResult:
    return gateway.run(
        argv,
        timeout=timeout,
        max_output=MAX_CALL_OUTPUT,
        grace=grace,
        env=env,
        tick=heartbeat,
        tick_seconds=float(leases.RENEW_SECONDS),
    )


def adoption_env(started: csdocs.Started | None) -> dict[str, str]:
    """The environment of the adopting ``exec`` or of ``resume``: this process's own, as for
    ``start`` (claude-session builds the session's environment from it by the rules ``start``
    stored, and needs the names in ``required_env_names`` among them). Nothing is added; no text
    of a candidate, a finding or a file is ever in it."""
    del started
    return dict(os.environ)


def _read_outcome_file(state: StateDir, proposal_id: str) -> str | None:
    path = os.path.join(str(state.root), OUTCOME_DIR, proposal_id + ".json")
    try:
        got = gateway.read_nofollow(path, MAX_CALL_OUTPUT)
    except OSError:
        return None
    if not got.regular or got.truncated:
        return None
    return got.data.decode("utf-8", "replace")


def outcome_path(state: StateDir, proposal_id: str) -> str:
    return os.path.join(str(state.root), OUTCOME_DIR, proposal_id + ".json")


def _clear_outcome_file(state: StateDir, proposal_id: str) -> None:
    """Remove a leftover outcome file of this proposal (an earlier run's, by exact name)."""
    root_fd = gateway.open_private_dir(str(state.root))
    try:
        directory = gateway.open_private_dir_at(root_fd, OUTCOME_DIR)
    finally:
        gateway.close_fd(root_fd)
    try:
        with contextlib.suppress(FileNotFoundError):
            gateway.unlink_at(directory, proposal_id + ".json")
    finally:
        gateway.close_fd(directory)


# --- classifying one call ---------------------------------------------------------------------


def _outcome_of(
    result: gateway.CallResult, state: StateDir, proposal_id: str, csession_id: str, run: int
) -> csdocs.Outcome | None:
    """The outcome object of an ``exec`` or ``resume`` call (its stdout, else the outcome file),
    only when it is for this session and run and agrees with the process exit code."""
    texts = [result.stdout]
    if not result.stdout.strip() or result.truncated:
        file_text = _read_outcome_file(state, proposal_id)
        texts = [] if file_text is None else [file_text]
    for text in texts:
        try:
            got = csdocs.parse_outcome(text)
        except csdocs.DocError:
            continue
        if got.csession_id == csession_id and got.run == run and got.exit_code == result.returncode:
            return got
    return None


def _envelope_of(result: gateway.CallResult) -> csdocs.Envelope | None:
    try:
        return csdocs.parse_envelope(result.stdout)
    except csdocs.DocError:
        return None


def classify_run(
    step: Literal["exec", "resume"],
    result: gateway.CallResult,
    *,
    state: StateDir,
    proposal_id: str,
    csession_id: str,
    run: int,
) -> tuple[csdocs.Outcome | None, Failure | None]:
    """An ``exec`` or ``resume`` call that was not the tool's own deadline: ``(outcome, failure)``.

    Exactly one of them is set unless the run is ``done`` (``(outcome, None)``). Anything that is
    not a consistent outcome object of this run, whatever the exit code, is
    ``claude_session_error``, except a ``resume`` refusal (exit 10 ``session_gone``, exit 20
    ``live``: ``already_running``) and a call that could not start (``session_not_started``).
    """
    if result.returncode is None:
        return None, not_started()
    if result.timed_out or result.truncated:
        return None, claude_session_error()
    got = _outcome_of(result, state, proposal_id, csession_id, run)
    if got is not None and result.returncode in (0, *range(11, 19)):
        return got, map_outcome(got, proposal_id)
    if step == "resume":
        if result.returncode == 10:
            return None, _failure(None, _error("refused.session_gone"), note=False)
        envelope = _envelope_of(result)
        if (
            result.returncode == 20
            and envelope is not None
            and (envelope.code, envelope.reason) == ("refused", "live")
        ):
            return None, _failure(None, _error("refused.already_running"), note=False)
    return None, claude_session_error()


# --- the run ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    """What one run needs. ``staged`` has its prompt written; ``lease`` is the proposal's."""

    db: Store
    lease: leases.Lease
    launch: draft.Launch
    gate: draft.LaunchGate
    staged: staging.Staged
    kind: Kind = "draft"
    labels: tuple[str, ...] = ()
    csession_id: str | None = None
    csession_dir: str | None = None
    """An edit's stored session: both are needed for ``kind="edit"``."""
    tick: Callable[[], None] | None = None
    """Renews an outer lease (``scan``'s) with every heartbeat; raises ``LeaseLost``."""

    @property
    def proposal_id(self) -> str:
        return self.staged.proposal_id


@dataclass(frozen=True)
class Collected:
    """A run that finished ``done`` with the sandbox as required. The artifact is claude-session's
    frozen copy (``csdocs.Artifact``, ``None`` with ``implicit`` or no artifact): opened and
    validated by ``artifact_step`` (``artifact.py``)."""

    csession_id: str
    csession_dir: str
    run: int
    run_token: str
    artifact: csdocs.Artifact | None
    end_reason: str
    cost_usd: float | None
    num_turns: int | None
    implicit: bool = False
    """The report is implicit or names no artifact: ``artifact_step`` stores ``no_artifact``."""


@dataclass
class _Progress:
    """What the run has stored so far (the ``except`` paths need it)."""

    csession_id: str | None = None
    run: int | None = None
    recorded: bool = False
    closed: bool = False
    lost: bool = False
    """The lease was taken over: nothing is written any more (the new holder's to recover)."""


def deadline_seconds(launch: draft.Launch) -> float:
    return launch.timeout + DEADLINE_SLACK


def stop_session(
    csession_id: str, heartbeat: _Heartbeat | None = None, run: int | None = None
) -> bool:
    """``claude-session stop <id> --grace 5s --json`` (60 s). True when the run is final after it;
    with ``run`` given, only when the run it stopped is that one (another run's end is not ours).

    The id is validated here; never raises for a failed call (False).
    """
    if csdocs.SESSION_ID_RE.fullmatch(csession_id) is None:
        raise ValueError("csession_id must be a claude-session id")
    argv = [PROGRAM, "stop", csession_id, "--grace", STOP_GRACE, "--json"]
    result = gateway.run(
        argv,
        timeout=STOP_TIMEOUT,
        max_output=MAX_CALL_OUTPUT,
        tick=heartbeat,
        tick_seconds=float(leases.RENEW_SECONDS),
    )
    if result.returncode not in (0, 12) or result.timed_out or result.truncated:
        return False
    try:
        stopped = csdocs.parse_stop(result.stdout)
    except csdocs.DocError:
        return False
    return (
        stopped.ended and stopped.csession_id == csession_id and (run is None or stopped.run == run)
    )


ForgetOutcome = Literal["purged", "unpurged", "gone", "live", "failed"]
"""``purged``: forgotten and the directories deleted. ``unpurged``: forgotten, but ``forget
--purge`` exited 12 with ``purged: false`` (an event left to deliver, or a directory that could
not be removed): the session stays forgotten and claude-session's ``reconcile`` deletes the
directories, so a retry exits 10 and is pointless. ``gone``: exit 10, already forgotten (or never
there). ``live``: exit 20, refused because the session is live (stop it first; retry later).
``failed``: anything else (a timeout, an unreadable document, another id): retry later."""
DONE_FORGET = ("purged", "unpurged", "gone")


def forget_session(csession_id: str, tick: Callable[[], None] | None = None) -> ForgetOutcome:
    """``claude-session forget <id> --purge --json`` (60 s). Never raises for a failed call and
    never blocks a result; ``prune`` retries what is not in ``DONE_FORGET`` (``forget.json`` of
    claude-session v0.45.2, ``docs/interface.md`` forget section). ``tick`` is called about every
    30 s while the call waits (a lease renewal)."""
    if csdocs.SESSION_ID_RE.fullmatch(csession_id) is None:
        raise ValueError("csession_id must be a claude-session id")
    result = gateway.run(
        [PROGRAM, "forget", csession_id, "--purge", "--json"],
        timeout=FORGET_TIMEOUT,
        max_output=MAX_CALL_OUTPUT,
        tick=tick,
        tick_seconds=float(leases.RENEW_SECONDS),
    )
    if result.returncode is None or result.timed_out or result.truncated:
        return "failed"
    if result.returncode == 10:
        return "gone"
    if result.returncode == 20:
        return "live"
    if result.returncode not in (0, 12):
        return "failed"
    try:
        got = csdocs.parse_forget(result.stdout)
    except csdocs.DocError:
        return "failed"
    if got.csession_id != csession_id or got.purged is None:
        return "failed"
    if got.purged:
        return "purged" if result.returncode == 0 else "failed"
    return "unpurged" if result.returncode == 12 else "failed"


def cleanup_session(csession_id: str) -> bool:
    """``forget_session`` for the callers that only need to know whether it is done."""
    return forget_session(csession_id) in DONE_FORGET


def _status(heartbeat: _Heartbeat, csession_id: str, run: int) -> csdocs.Status | None:
    result = _call(
        [PROGRAM, "status", csession_id, "--run", str(run), "--json"],
        STATUS_TIMEOUT,
        heartbeat,
    )
    if not result.ok:
        return None
    try:
        return csdocs.parse_status(result.stdout)
    except csdocs.DocError:
        return None


def _record(job: Job, progress: _Progress, csession_id: str, run: int) -> None:
    """The session id and run on the row, with the open run record, in one transaction."""
    # the id is noted first: a failed store write must still stop the session it did not record
    progress.csession_id, progress.run = csession_id, run
    with job.db.write() as tx:
        proposals.record_run(
            tx,
            job.proposal_id,
            kind=job.kind,
            run=run,
            run_token=job.staged.run_token,
            csession_id=csession_id,
            lease=job.lease,
            target_sha256=job.staged.target.sha256,
        )
    progress.recorded = True


def _close(
    job: Job,
    progress: _Progress,
    failure: Failure | None,
    state: str | None = None,
    done: csdocs.Outcome | None = None,
    artifact: csdocs.Artifact | None = None,
) -> None:
    """Close the open run record (once): with the failure's closed names, or, for a ``done``
    run, its outcome and the hash of the frozen artifact. It closes by key (proposal and run), so
    a record whose commit landed just before a signal is closed too; with no row it is a no-op."""
    if progress.closed or progress.lost or progress.run is None:
        return
    outcome = failure.outcome if failure is not None else None
    end_reason = failure.end_reason if failure is not None else None
    if done is not None:
        outcome, end_reason = done.outcome, done.end_reason
    with job.db.write() as tx:
        proposals.close_run(
            tx,
            job.proposal_id,
            progress.run,
            state=state or (failure.state if failure is not None else "unknown"),
            outcome=outcome,
            end_reason=end_reason,
            artifact_sha256=None if artifact is None else artifact.sha256,
        )
    progress.closed = True


def status_report(
    status: csdocs.Status, *, csession_id: str, run: int, sandbox_required: bool
) -> csdocs.Report | None:
    """The ``done`` report of run ``run`` as ``status`` shows it, or ``None`` when the run may not
    be read at all: another session or run, a run that is not ``exited``, headless and ``done``
    with a ``done`` report, or (under ``draft.sandbox: required``) one whose sandbox was not
    active. Shared by the live path and by recovery."""
    if sandbox_required and status.sandbox_active is not True:
        return None
    report = status.report
    if (
        status.csession_id != csession_id
        or status.run != run
        or status.current_run != run
        or status.state != "exited"
        or status.mode != "headless"
        or status.outcome != "done"
        or report is None
        or report.status != "done"
    ):
        return None
    return report


def _sandbox_and_artifact(
    job: Job, status: csdocs.Status, outcome: csdocs.Outcome
) -> tuple[csdocs.Artifact | None, bool] | None:
    """``(frozen artifact or None, implicit)`` of a ``done`` run, or ``None`` when the run may not
    be read at all. An implicit report or one without an artifact is returned as such: Artifact
    validation step 1 stores ``no_artifact`` for it.

    Under ``draft.sandbox: required`` a run whose sandbox was not active is never read.
    """
    report = status_report(
        status,
        csession_id=outcome.csession_id,
        run=outcome.run,
        sandbox_required=job.launch.sandbox == "required",
    )
    if report is None:
        return None
    mine = outcome.report.artifact if outcome.report is not None else None
    theirs = report.artifact
    if (mine is None) != (theirs is None):  # an artifact on one side only: fail closed
        return None
    if (
        mine is not None
        and theirs is not None
        and (mine.sha256 != theirs.sha256 or mine.name != theirs.name)
    ):
        return None
    if report.implicit or report.artifact is None:
        return None, True
    return report.artifact, False


def run_session(job: Job) -> Collected:
    """Run one drafting session to its end. Returns a ``Collected`` for a ``done`` run, raises
    ``SessionFailure`` for every other end (the caller stores it) and ``CliError``
    ``already_running`` when the lease was taken over (nothing is written then).

    Any other exception, a signal included, stops the stored session first (best effort) and
    propagates; an edit run records ``last_revision_error: interrupted`` for a signal.
    """
    if job.kind == "edit" and (job.csession_id is None or job.csession_dir is None):
        raise ValueError("an edit run needs the stored session")
    heartbeat = _Heartbeat(job.db, job.lease, job.tick)
    progress = _Progress()
    try:
        return _run(job, heartbeat, progress)
    except LeaseLost:
        progress.lost = True
        raise _error("refused.already_running") from None
    except SessionFailure as exc:
        _settle_failure(job, progress, exc)
        raise
    except BaseException as exc:
        _abort(job, heartbeat, progress, exc)
        raise
    finally:
        if not progress.lost:  # the run ended: its per-run outcome file goes
            with contextlib.suppress(Exception):
                _clear_outcome_file(job.gate.state, job.proposal_id)


def _settle_failure(job: Job, progress: _Progress, exc: SessionFailure) -> None:
    """Close the run record; an edit run that claude-session never allocated is taken back."""
    with contextlib.suppress(Exception):
        _close(job, progress, exc.failure)


def _abort(job: Job, heartbeat: _Heartbeat, progress: _Progress, exc: BaseException) -> None:
    """End the run after an exception or a signal. Every step runs even when an earlier one is
    interrupted by a second signal (that signal is raised after the last step). A lost lease
    ends the steps: nothing is written after a takeover."""
    pending: BaseException | None = None

    def step(action: Callable[[], object]) -> None:
        nonlocal pending
        if progress.lost:
            return
        try:
            action()
        except LeaseLost:
            progress.lost = True
        except Exception:  # noqa: BLE001  (best effort: the original exception propagates)
            pass
        except BaseException as signal_exit:  # a second signal: finish the steps, then raise it
            pending = pending or signal_exit

    csession_id = progress.csession_id
    if csession_id is not None:
        step(lambda: _end_unconfirmed(job, heartbeat, progress, csession_id, take_back=False))
        step(lambda: _close(job, progress, None, "unknown"))
        if job.kind == "draft":  # a first draft that is interrupted ends failed: forget it
            step(lambda: cleanup_session(csession_id))
    if job.kind == "edit" and not isinstance(exc, Exception) and progress.run is not None:
        run = progress.run
        step(lambda: fail_revision(job.db, job.lease, interrupted(), run=run))
    if progress.run is not None and not progress.closed and csession_id is not None:
        step(lambda: _close(job, progress, None, "unknown"))  # a signal inside the first close
    if pending is not None:
        raise pending


def interrupted() -> Failure:
    return Failure("interrupted", _error("internal"))


def _run(job: Job, heartbeat: _Heartbeat, progress: _Progress) -> Collected:
    staged = job.staged
    state = job.gate.state
    _clear_outcome_file(state, job.proposal_id)
    heartbeat()
    if job.kind == "draft":
        started = _start(job, heartbeat, progress)
        csession_id, csession_dir, argv = (
            started.csession_id,
            started.csession_dir,
            list(started.argv),
        )
        env = adoption_env(started)
        step: Literal["exec", "resume"] = "exec"
    else:
        assert job.csession_id is not None and job.csession_dir is not None
        csession_id, csession_dir = job.csession_id, job.csession_dir
        _record(job, progress, csession_id, staged.run)
        flags = staged.launch_flags(job.launch, resume=True)
        argv = [PROGRAM, "resume", csession_id, *flags]
        env = adoption_env(None)
        step = "resume"
    argv += ["--outcome-file", outcome_path(state, job.proposal_id), "--json"]
    result = _call(argv, deadline_seconds(job.launch), heartbeat, grace=KILL_WAIT, env=env)
    if result.timed_out:
        _end_unconfirmed(job, heartbeat, progress, csession_id)
        raise SessionFailure(claude_session_error())
    outcome, failure = classify_run(
        step,
        result,
        state=state,
        proposal_id=job.proposal_id,
        csession_id=csession_id,
        run=staged.run,
    )
    if failure is not None:
        cost = turns = None
        if outcome is not None and outcome.phase == "session":
            seen = _status(heartbeat, csession_id, staged.run)
            if seen is not None:
                cost, turns = seen.cost_usd, seen.num_turns
        elif outcome is None:
            # no consistent outcome: the run may be live or pending; end it when it is ours
            _end_unconfirmed(job, heartbeat, progress, csession_id, stop=failure.reason is not None)
        raise SessionFailure(failure, cost_usd=cost, num_turns=turns)
    assert outcome is not None
    seen = _status(heartbeat, csession_id, staged.run)
    found = None if seen is None else _sandbox_and_artifact(job, seen, outcome)
    if seen is None or found is None:
        raise SessionFailure(claude_session_error(outcome), cost_usd=None, num_turns=None)
    artifact, implicit = found
    _close(job, progress, None, outcome.state, outcome, None if implicit else artifact)
    return Collected(
        csession_id, csession_dir, staged.run, staged.run_token, artifact, outcome.end_reason,
        seen.cost_usd, seen.num_turns, implicit,
    )  # fmt: skip


def _stop_quietly(csession_id: str, heartbeat: _Heartbeat | None, run: int | None = None) -> None:
    """``stop_session`` that never fails the caller, except for a lost lease (``LeaseLost``)."""
    try:
        stop_session(csession_id, heartbeat, run)
    except LeaseLost:
        raise
    except Exception:  # noqa: BLE001  (best effort)
        pass


def _end_unconfirmed(
    job: Job,
    heartbeat: _Heartbeat,
    progress: _Progress,
    csession_id: str,
    *,
    stop: bool = True,
    take_back: bool = True,
) -> None:
    """A run without a consistent outcome: end it when it is ours.

    A first draft's session is ours alone, so its exact id is stopped. An edit's session is the
    kept one: ``status`` first, and ``stop`` only when its ``current_run`` is the run we recorded
    and that run is live. A ``current_run`` below it means claude-session never allocated the run
    (taken back with ``take_back``); above it, someone else's later run is never stopped.
    """
    if job.kind == "draft":
        if stop:
            _stop_quietly(csession_id, heartbeat)
        return
    run = progress.run
    if run is None:
        return
    result = _call([PROGRAM, "status", csession_id, "--json"], STATUS_TIMEOUT, heartbeat)
    seen = None
    if result.ok:
        try:
            seen = csdocs.parse_status(result.stdout)
        except csdocs.DocError:
            seen = None
    if seen is None:  # unreadable status: the session is ours, a live run left running is worse
        if stop:
            _stop_quietly(csession_id, heartbeat)
        return
    if seen.csession_id != csession_id:
        return
    if seen.current_run < run:
        if take_back:
            with job.db.write() as tx:
                proposals.unrecord_run(tx, job.proposal_id, run, lease=job.lease)
            progress.recorded = False
        return
    if (
        stop
        and seen.current_run == run
        and seen.run == run
        and seen.run_state in csdocs.LIVE_STATES
    ):
        _stop_quietly(csession_id, heartbeat, run)


def _dir_matches(plan_cwd: str, csession_dir: str, csession_id: str) -> bool:
    """The start plan names the session directory of the placeholder id; the session actually
    started must be the same place for its own id: ``<sessions>/<id>``, cwd ``<dir>/work``."""
    if posixpath.basename(plan_cwd) != "work":
        return False
    planned = posixpath.dirname(plan_cwd)
    if posixpath.basename(planned) != PLACEHOLDER_SESSION:
        return False
    expected = posixpath.join(posixpath.dirname(planned), csession_id)
    return os.path.realpath(expected) == os.path.realpath(csession_dir)


def _start(job: Job, heartbeat: _Heartbeat, progress: _Progress) -> csdocs.Started:
    plan = job.gate.start_plan()  # the one dry run of this command (its failure was raised early)
    staged = job.staged
    flags = staged.launch_flags(job.launch, labels=job.labels)
    result = _call([PROGRAM, "start", *flags, "--json"], START_TIMEOUT, heartbeat)
    if result.returncode is None:
        raise SessionFailure(not_started())
    if result.timed_out or result.truncated:
        raise SessionFailure(claude_session_error())
    if result.returncode == 12:
        envelope = _envelope_of(result)
        if (
            envelope is not None
            and envelope.code == "launch_failed"
            and envelope.csession_id is not None
            and envelope.run is not None
        ):
            _record(job, progress, envelope.csession_id, envelope.run)
            raise SessionFailure(
                Failure(
                    "session_not_started",
                    _error("failed.session_not_started"),
                    state="not-started",
                    outcome="not-started",
                    end_reason=envelope.end_reason,
                )
            )
        raise SessionFailure(claude_session_error())
    if result.returncode != 0:
        raise SessionFailure(claude_session_error())
    try:
        started = csdocs.parse_start(result.stdout)
    except csdocs.DocError:
        raise SessionFailure(claude_session_error()) from None
    _record(job, progress, started.csession_id, started.run)
    if started.run != staged.run:
        _stop_quietly(started.csession_id, heartbeat)
        raise SessionFailure(claude_session_error())
    if not _dir_matches(plan.cwd, started.csession_dir, started.csession_id):
        _stop_quietly(started.csession_id, heartbeat)  # cancels the pending run
        raise SessionFailure(
            _failure("session_not_started", _error("failed.launch_settings_mismatch"))
        )
    return started


# --- storing a failure ------------------------------------------------------------------------


def fail_draft(db: Store, lease: leases.Lease, proposal_id: str, exc: SessionFailure) -> None:
    """A first draft that did not finish: ``drafting`` to ``failed`` with the stored reason (the
    reserved slot stays used), the cost of the run when known. Never called for ``reason=None``."""
    failure = exc.failure
    if failure.reason is None:
        raise ValueError("this failure leaves the row unchanged")
    fields: dict[str, Any] = {}
    if exc.cost_usd is not None:
        fields["cost_usd"] = exc.cost_usd
    if exc.num_turns is not None:
        fields["num_turns"] = exc.num_turns
    with db.write() as tx:
        proposals.transition(
            tx, proposal_id, "draft_failed", lease=lease, reason=failure.reason, fields=fields
        )


def fail_revision(
    db: Store,
    lease: leases.Lease,
    failure: Failure,
    *,
    run: int,
    also: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """A revision that did not finish: the proposal stays as it is; ``last_revision_error``
    ``{reason, run, at}`` is stored unless the failure is a veto, an escalation or a refusal.
    ``also`` runs inside the same transaction first (recovery closes the run record there)."""
    if failure.reason is None or not failure.note:
        return
    error = {"reason": failure.reason, "run": run, "at": format_ts(gateway.now())}
    with db.write() as tx:
        if also is not None:
            also(tx)
        proposals.note_revision_error(tx, lease.object_id, error, lease=lease)


# --- the draft step ---------------------------------------------------------------------------


ArtifactStep = Callable[[prepare.Prepared, staging.Staged, Collected], None]
"""``artifact_step(prepared, staged, collected)``: validate the artifact (issue #27) and write the
final state (``ready`` or ``no_change``) with ``proposals.transition``. May raise a ``CliError``
after it stored the row's final state. The lease is released by ``draft_step``."""


artifact_step: ArtifactStep = artifact.artifact_step
"""The artifact validation of issue #27 (``artifact.py``); tests replace it. The success rule
(``--again`` promotion in the transition that stores ``ready``, then ``post-attention``) is the
hand-off's, after this step returns (``commands.cmd_propose``)."""


def _keep_session(db: Store, proposal_id: str) -> bool:
    with db.read() as conn:
        row = proposals.get(conn, proposal_id)
    return row is not None and row.state in ("ready", "no_change")


def _finish(
    prepared: prepare.Prepared,
    csession_id: str | None,
    *,
    verify: bool = False,
    release: bool = True,
) -> None:
    """After the result is stored: forget the session unless the proposal is ``ready`` or
    ``no_change`` (best effort, never blocking), then release the lease unless ``release`` is
    false (``edit`` keeps it through its log write). ``verify`` rechecks the session's ownership
    first: a session read back from the store (an edit's) is not known to be ours."""
    from . import sessioncleanup  # local: ``sessioncleanup`` imports this module

    try:
        if csession_id is not None and not _keep_session(prepared.db, prepared.row.id):
            with contextlib.suppress(Exception):
                # the session this call just ran: no ownership check, but it is recorded so
                # ``prune`` does not look at it again
                sessioncleanup.forget_stored(
                    prepared.db, prepared.row.id, csession_id, verify=verify
                )
    finally:
        if release:
            with contextlib.suppress(Exception):
                leases.release(prepared.db, prepared.lease)


def draft_step(prepared: prepare.Prepared) -> None:
    """``propose``'s model step for a first draft (steps 12 and 13 of the order of checks).

    Stages the inputs and the prompt, runs the session, stores a failure (``failed`` with its
    reason, lease released, session forgotten) and raises its error; a ``done`` run goes to
    ``artifact_step``. Cleans the staged files in every case.
    """
    row_id = prepared.row.id
    try:
        staged = staging.stage_prepared(prepared)
    except CliError as exc:  # the target may not be staged (a secret, too large, changed)
        _fail_unstarted(prepared)
        raise exc
    csession_id: str | None = None
    try:
        staged.write_prompt("draft", candidate=prepared.candidate)
        job = Job(
            prepared.db, prepared.lease, prepared.launch, prepared.gate, staged, "draft",
            prepared.labels, tick=prepared.tick,
        )  # fmt: skip
        try:
            collected = run_session(job)
        except SessionFailure as exc:
            csession_id = _stored_session(prepared.db, row_id)
            fail_draft(prepared.db, prepared.lease, row_id, exc)
            _finish(prepared, csession_id)
            raise exc.failure.error from None
        csession_id = collected.csession_id
        try:
            artifact_step(prepared, staged, collected)
        finally:
            _finish(prepared, csession_id)
    finally:
        staged.cleanup()


def _stored_session(db: Store, proposal_id: str) -> str | None:
    with db.read() as conn:
        row = proposals.get(conn, proposal_id)
    return None if row is None else row.data["csession_id"]


def _fail_unstarted(prepared: prepare.Prepared) -> None:
    with contextlib.suppress(Exception):
        with prepared.db.write() as tx:
            proposals.transition(
                tx, prepared.row.id, "draft_failed", lease=prepared.lease,
                reason="session_not_started",
            )  # fmt: skip
    with contextlib.suppress(Exception):
        leases.release(prepared.db, prepared.lease)


__all__ = [
    "OUTCOME_ROWS",
    "Collected",
    "Failure",
    "Job",
    "LeaseLost",
    "SessionFailure",
    "artifact_step",
    "cleanup_session",
    "draft_step",
    "fail_draft",
    "fail_revision",
    "map_outcome",
    "run_session",
    "stop_session",
]
