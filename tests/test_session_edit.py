# ruff: noqa: F811, F401
"""A revision run (``claude-session resume``): ``session.run_session`` with ``kind="edit"``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from self_improve import leases, prepare, proposals, session, sigexit, staging, statedir, store
from self_improve.errors import CliError

from .fakemod import fake as fakedocs
from .fakes import FakeScript
from .test_propose import (
    RETRO,
    cli,
    fake,
    modes,
    skill,
    work,
)
from .test_session import (
    ID,
    Seam,
    Spy,
    argv_of,
    row,
    run_rows,
    seam,
    spy,
    steps,
)


class Edit:
    """A ``ready``-ish proposal with a kept session, and a ``Job`` for its second run."""

    def __init__(self, fake: FakeScript, seam: Seam, work: Path, capsys: Any) -> None:
        path = skill(work)
        code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
        assert code == 0
        self.pid = doc["proposals"][0]["id"]
        self.prepared = seam.seen[0][0]
        self.fake = fake
        self.db = store.open_store()
        self.lease = leases.acquire(self.db, self.pid)

    def job(self, run: int = 2) -> session.Job:
        p = self.prepared
        state = statedir.ensure_state_dir()
        staged = staging.stage(
            state,
            proposal_id=self.pid,
            run=run,
            revision=run,
            resolved=p.resolved,
            target_class="skill",
            risk="medium",
            context=p.context,
            cfg=p.cfg,
            screen=prepare.Screen.of(p.cfg),
        )
        staged.write_prompt("revise", candidate=p.candidate, instruction="Make it shorter.")
        return session.Job(
            self.db,
            self.lease,
            p.launch,
            p.gate,
            staged,
            "edit",
            (),
            csession_id=ID,
            csession_dir=f"/fake/state/sessions/{ID}",
        )

    def revision_error(self) -> dict[str, Any] | None:
        raw = self.db.conn.execute("SELECT last_revision_error FROM proposals").fetchone()[0]
        return None if raw is None else json.loads(raw)

    def close(self) -> None:
        self.db.close()


@pytest.fixture
def edit(fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]) -> Any:
    e = Edit(fake, seam, work, capsys)
    yield e
    e.close()


def test_a_done_revision_is_collected_with_its_own_run(edit: Edit, fake: FakeScript) -> None:
    got = session.run_session(edit.job())
    assert got.run == 2 and got.csession_id == ID
    argv = argv_of(fake, "resume")
    assert argv[:2] == ["resume", ID] and argv[-1] == "--json"
    assert "--cwd" not in argv and "--label" not in argv  # item 7: the same set without them
    assert argv[argv.index("--reset") + 1] == "model"
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert "--outcome-file" in argv
    assert steps(fake)[-2:] == ["resume", "status"]
    assert row("runs, state") == (2, "no_change")
    assert [r[:4] for r in run_rows()] == [(1, "draft", ID, "exited"), (2, "edit", ID, "exited")]
    assert edit.revision_error() is None


@pytest.mark.parametrize(
    ("token", "reason", "note"),
    [
        ("blocked", "session_blocked", True),
        ("needs-input", "session_needs_input", True),
        ("exited-unreported", "session_unreported", True),
        ("killed", "session_killed", True),
        ("timeout", "session_timeout", True),
        ("lost", "session_lost", True),
        ("failed", "session_failed", True),
        ("not-started", "session_not_started", True),
        ("vetoed", "session_not_started", False),
        ("escalated", "hook_escalated", False),
    ],
)
def test_a_failed_revision_leaves_the_proposal_and_notes_the_error(
    edit: Edit, fake: FakeScript, token: str, reason: str, note: bool
) -> None:
    fake.outcome("resume", token)
    job = edit.job()
    with pytest.raises(session.SessionFailure) as exc:
        session.run_session(job)
    failure = exc.value.failure
    assert failure.reason == reason and failure.note is note
    session.fail_revision(edit.db, edit.lease, failure, run=2)
    err = edit.revision_error()
    if note:
        assert err is not None and err["reason"] == reason and err["run"] == 2
        assert set(err) == {"reason", "run", "at"}
    else:
        assert err is None
    assert row("state, runs") == ("no_change", 2)  # the run was allocated, so it counts
    assert run_rows()[-1][3] != "open"
    assert "forget" not in steps(fake)  # a revision never forgets the kept session


@pytest.mark.parametrize(
    ("script", "reason", "code"),
    [
        ({"exit": 10}, "session_gone", 20),
        ({"exit": 20, "doc": {"error": {"reason": "live"}}}, "already_running", 20),
    ],
)
def test_resume_refusals_leave_the_proposal_unchanged_and_take_the_run_back(
    edit: Edit, fake: FakeScript, script: dict[str, Any], reason: str, code: int
) -> None:
    fake.script("claude-session", "resume", script)
    with pytest.raises(session.SessionFailure) as exc:
        session.run_session(edit.job())
    failure = exc.value.failure
    assert failure.reason is None and failure.note is False
    assert (failure.error.exit_code, failure.error.details["reason"]) == (code, reason)
    session.fail_revision(edit.db, edit.lease, failure, run=2)
    assert edit.revision_error() is None
    assert row("runs") == (1,)  # claude-session never allocated run 2
    assert [r[0] for r in run_rows()] == [1]
    assert "stop" not in steps(fake)


@pytest.mark.parametrize(
    "script",
    [
        {"exit": 20},  # the default refusal is "live" ... see below
        {"exit": 1},
        {"exit": 2},
        {"exit": 21},
        {"raw": "garbage", "exit": 0},
        {"raw": "", "exit": 12},
    ],
)
def test_other_resume_results_are_claude_session_error(
    edit: Edit, fake: FakeScript, script: dict[str, Any]
) -> None:
    if script == {"exit": 20}:
        script = {"exit": 20, "doc": {"error": {"reason": "tainted"}}}
    fake.script("claude-session", "resume", script)
    with pytest.raises(session.SessionFailure) as exc:
        session.run_session(edit.job())
    assert exc.value.failure.reason == "claude_session_error"
    assert exc.value.failure.error.details["retryable"] is True
    assert row("runs") == (1,)  # no allocation: status says current_run is 1


def test_a_run_that_claude_session_did_allocate_stays_counted_without_an_outcome(
    edit: Edit, fake: FakeScript
) -> None:
    fake.script("claude-session", "resume", {"raw": "", "exit": 1})
    fake.script("claude-session", "status", {"doc": {"current_run": 2}})
    with pytest.raises(session.SessionFailure):
        session.run_session(edit.job())
    assert row("runs") == (2,)


def test_the_resume_deadline_stops_the_exact_session(
    edit: Edit, fake: FakeScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "deadline_seconds", lambda _launch: 0.6)
    monkeypatch.setattr(session, "KILL_WAIT", 1.0)
    fake.script("claude-session", "resume", {"delay": 8})
    with pytest.raises(session.SessionFailure) as exc:
        session.run_session(edit.job())
    assert exc.value.failure.reason == "claude_session_error"
    assert argv_of(fake, "stop") == ["stop", ID, "--grace", "5s", "--json"]


def test_a_signal_during_a_revision_notes_interrupted_and_stops_the_session(
    edit: Edit, fake: FakeScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    count: list[int] = []

    def renew(_db: Any, lease: Any) -> Any:
        count.append(1)
        if len(count) > 2:
            raise sigexit.SignalExit(130)
        return lease

    monkeypatch.setattr(leases, "renew", renew)
    fake.script("claude-session", "resume", {"delay": 8})
    with pytest.raises(sigexit.SignalExit):
        session.run_session(edit.job())
    err = edit.revision_error()
    assert err is not None and err["reason"] == "interrupted" and err["run"] == 2
    assert row("state") == ("no_change",)
    assert argv_of(fake, "stop")[1] == ID and "forget" not in steps(fake)


def test_a_lease_taken_over_during_a_revision_writes_nothing(
    edit: Edit, fake: FakeScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    count: list[int] = []

    def renew(_db: Any, lease: Any) -> Any:
        count.append(1)
        return lease if len(count) < 2 else None

    monkeypatch.setattr(leases, "renew", renew)
    fake.script("claude-session", "resume", {"delay": 8})
    with pytest.raises(CliError) as exc:
        session.run_session(edit.job())
    assert exc.value.details["reason"] == "already_running"
    assert edit.revision_error() is None and "stop" not in steps(fake)


def test_an_edit_job_needs_the_stored_session(edit: Edit) -> None:
    job = edit.job()
    bad = session.Job(job.db, job.lease, job.launch, job.gate, job.staged, "edit")
    with pytest.raises(ValueError):
        session.run_session(bad)


def test_a_done_revision_with_a_sandbox_that_was_not_active_is_never_read(
    edit: Edit, fake: FakeScript
) -> None:
    fake.script("claude-session", "status", {"doc": {"run": {"sandbox_active": False}}})
    with pytest.raises(session.SessionFailure) as exc:
        session.run_session(edit.job())
    assert exc.value.failure.reason == "claude_session_error"
