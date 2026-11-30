# ruff: noqa: F811, F401
"""Start, adopt and collect a first draft through ``propose``, against the fake claude-session."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from self_improve import csdocs, gateway, leases, proposals, session, sigexit, staging, store
from self_improve.cli import main
from self_improve.commands import cmd_propose

from .fakemod import fake as fakedocs
from .fakes import FakeScript
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    candidate,
    cli,
    fake,
    modes,
    set_candidates,
    skill,
    slots,
    work,
)

ID = fakedocs.SESSION
HOSTILE = "HOSTILE-MARK-$(touch /tmp/pwned)-`id`-‮"


# --- helpers ----------------------------------------------------------------------------------


def row(columns: str = "state, reason") -> tuple[Any, ...]:
    with store.open_store() as db:
        rows = db.conn.execute(f"SELECT {columns} FROM proposals").fetchall()
    assert len(rows) == 1
    return tuple(rows[0])


def run_rows() -> list[tuple[Any, ...]]:
    with store.open_store() as db:
        return [
            tuple(r)
            for r in db.conn.execute(
                "SELECT run_number, kind, csession_id, state, outcome, end_reason FROM runs"
            )
        ]


def lease_count() -> int:
    with store.open_store() as db:
        return db.conn.execute("SELECT count(*) FROM leases").fetchone()[0]


def steps(script: FakeScript) -> list[str]:
    return [c["step"] for c in script.calls("claude-session")]


def outcome_file(pid: str) -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "self-improve" / "outcomes" / f"{pid}.json"


def leaks(argv: list[str], kw: dict[str, Any], needle: str = HOSTILE) -> list[str]:
    """Where ``needle`` appears in one ``gateway.run`` call: per argv element, stdin, env."""
    found = [f"argv[{i}]" for i, a in enumerate(argv) if needle in a]
    if needle in (kw.get("stdin") or ""):
        found.append("stdin")
    env = kw.get("env") or {}
    found += [f"env[{k}]" for k, v in env.items() if needle in k or needle in v]
    return found


def argv_of(script: FakeScript, step: str) -> list[str]:
    (call,) = [c for c in script.calls("claude-session") if c["step"] == step]
    return call["argv"]


class Spy:
    """Records every ``gateway.run`` call and can answer a step instead of the fake."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.answers: dict[str, Callable[[list[str]], gateway.CallResult]] = {}
        self.before: dict[str, Callable[[], None]] = {}
        real = gateway.run

        def wrapper(argv: list[str], **kw: Any) -> gateway.CallResult:
            self.calls.append((list(argv), kw))
            name = self.step(argv)
            if name in self.before:
                self.before[name]()
            if name in self.answers:
                return self.answers[name](argv)
            return real(argv, **kw)

        monkeypatch.setattr(gateway, "run", wrapper)

    @staticmethod
    def step(argv: list[str]) -> str:
        if len(argv) > 1 and argv[1] in ("start", "resume", "status", "stop", "forget", "exec"):
            return argv[1] + ("_dry_run" if "--dry-run" in argv else "")
        return "other"

    def of(self, step: str) -> list[tuple[list[str], dict[str, Any]]]:
        return [c for c in self.calls if self.step(c[0]) == step]


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Spy:
    return Spy(monkeypatch)


def not_started(argv: list[str]) -> gateway.CallResult:
    return gateway.CallResult(tuple(argv), None, "", "", error="FileNotFoundError: gone")


class Seam:
    """A stand-in artifact step that finishes the row as ``no_change``."""

    def __init__(self) -> None:
        self.seen: list[tuple[Any, Any, session.Collected]] = []

    def __call__(self, prepared: Any, staged: Any, collected: session.Collected) -> None:
        self.seen.append((prepared, staged, collected))
        text = prepared.resolved.opened.target.text
        import hashlib

        fields = {
            "revision": 1,
            "runs": 1,
            "outcome": "no_change",
            "rationale": "Nothing to change.",
            "post_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        with prepared.db.write() as tx:
            proposals.transition(
                tx, prepared.row.id, "draft_no_change", lease=prepared.lease, fields=fields
            )


@pytest.fixture
def seam(monkeypatch: pytest.MonkeyPatch) -> Seam:
    s = Seam()
    monkeypatch.setattr(session, "artifact_step", s)
    return s


def propose(capsys: pytest.CaptureFixture[str], work: Path, *extra: str) -> tuple[int, Any, Path]:
    path = skill(work)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), *extra)
    return code, doc, path


# --- the happy path ---------------------------------------------------------------------------


def test_a_done_run_reaches_the_artifact_step_and_the_session_is_kept(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = propose(capsys, work, "--label", "k=v")
    assert code == 0 and doc["proposals"][0]["state"] == "no_change"
    assert [s for s in steps(fake) if s not in ("version", "start_dry_run")] == [
        "start", "exec", "status"]  # fmt: skip
    (_, staged, got) = seam.seen[0]
    assert got.artifact is not None
    assert got.csession_id == ID and got.run == 1 and got.run_token == staged.run_token
    assert got.artifact.path == "/fake/artifact/proposal.json" and got.cost_usd == 0.01
    assert row("csession_id, runs, state") == (ID, 1, "no_change")
    assert run_rows() == [(1, "draft", ID, "exited", "done", "normal")]
    with store.open_store() as db:
        stored = db.conn.execute("SELECT artifact_sha256 FROM runs").fetchone()[0]
    assert stored == got.artifact.sha256
    assert lease_count() == 0 and slots() == 1
    assert not outcome_file(doc["proposals"][0]["id"]).exists()  # per-run file, deleted at the end


def test_the_hostile_text_checker_flags_a_planted_leak() -> None:
    assert leaks(["claude-session", "start", "--x", f"a{HOSTILE}b"], {}) == ["argv[3]"]
    assert leaks(["claude-session"], {"stdin": HOSTILE}) == ["stdin"]
    assert leaks(["claude-session"], {"env": {"K": HOSTILE, "P": "ok"}}) == ["env[K]"]
    assert leaks(["claude-session", "start"], {"env": {"K": "v"}, "stdin": None}) == []


def test_the_start_call_carries_every_flag_and_only_validated_values(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    set_candidates(fake, {**candidate("c1"), "proposal": HOSTILE, "target_hint": HOSTILE})
    code, doc, _ = propose(capsys, work, "--label", "k=v")
    assert code == 0
    argv = argv_of(fake, "start")
    pid = doc["proposals"][0]["id"]
    assert argv[0] == "start" and argv[-1] == "--json"
    assert "--dry-run" not in argv
    flag = lambda name: [argv[i + 1] for i, a in enumerate(argv) if a == name]  # noqa: E731
    assert flag("--kind") == ["improve"] and flag("--mode") == ["headless"]
    assert "--reads-third-party" in argv and "--no-implicit-done" in argv
    assert flag("--cwd") == ["session-dir"] and flag("--setting-sources") == [""]
    assert flag("--label") == ["owner=self-improve", f"proposal={pid}", "k=v"]
    (prompt,) = flag("--prompt-file")
    assert prompt.endswith(f"/prompts/{pid}/run-1.md")
    inputs = flag("--input-file")
    assert [os.path.basename(p) for p in inputs] == ["request.json", "target.md"]
    for call in fake.calls():
        assert all(HOSTILE not in a for a in call["argv"]) and HOSTILE not in call["stdin"]
    assert {spy.step(a) for a, _ in spy.calls} >= {"start", "exec", "status"}
    for call_argv, kw in spy.calls:
        assert leaks(call_argv, kw) == [], call_argv
    # the staged files are removed again when the run ends
    assert not os.path.exists(prompt) and not os.path.exists(inputs[0])


def test_the_exec_argv_is_the_printed_one_plus_the_outcome_file_and_json(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    code, doc, _ = propose(capsys, work)
    assert code == 0
    pid = doc["proposals"][0]["id"]
    ((argv, kw),) = spy.of("exec")
    state = Path(os.environ["XDG_STATE_HOME"]) / "self-improve"
    assert argv[1:] == ["exec", "--session-id", ID, "--run", "1", "--outcome-file",
                        str(state / "outcomes" / f"{pid}.json"), "--json"]  # fmt: skip
    assert os.path.isabs(argv[0]) and os.path.basename(argv[0]) == "claude-session"
    assert kw["timeout"] == 600.0 + session.DEADLINE_SLACK and kw["grace"] == session.KILL_WAIT
    assert kw["max_output"] == session.MAX_CALL_OUTPUT


def test_the_adopting_exec_gets_the_environment_with_the_required_names(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setenv("SI_REQUIRED_NAME", "value")
    doc = {**fakedocs.start_doc(1), "required_env_names": ["SI_REQUIRED_NAME", "OTHER_*"]}
    fake.script("claude-session", "start", {"doc": doc})
    code, _, _ = propose(capsys, work)
    assert code == 0
    ((_, kw),) = spy.of("exec")
    assert kw["env"]["SI_REQUIRED_NAME"] == "value" and kw["env"] == dict(os.environ)


def test_the_session_is_stored_before_the_exec_starts(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    seen: list[Any] = []
    spy.before["exec"] = lambda: seen.append(
        (row("csession_id, runs, state"), run_rows(), lease_count())
    )
    assert propose(capsys, work)[0] == 0
    assert seen == [((ID, 1, "drafting"), [(1, "draft", ID, "open", None, None)], 1)]


def test_the_lease_is_renewed_while_the_run_waits(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    renewals: list[int] = []
    real = leases.renew
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    monkeypatch.setattr(leases, "renew", lambda db, lease: renewals.append(1) or real(db, lease))
    fake.script("claude-session", "exec", {"delay": 1.3})
    assert propose(capsys, work)[0] == 0
    assert len(renewals) >= 4


def test_a_lease_taken_over_stops_the_run_and_writes_nothing(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    calls = []

    def lost(_db: Any, _lease: Any) -> None:
        calls.append(1)
        return None if len(calls) > 1 else _lease

    monkeypatch.setattr(leases, "renew", lost)
    fake.script("claude-session", "exec", {"delay": 5})
    code, doc, _ = propose(capsys, work)
    assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
    assert seam.seen == []
    assert row("state, csession_id") == ("drafting", ID)  # the new holder's to recover


# --- the outcome table, derived from the interface (Draft launch item 10) -----------------------

# token -> (command exit, envelope code, details.reason, stored failed reason, extra details)
EXEC_ROWS = {
    "blocked": (13, "needs_human", "session_blocked", "session_blocked", {}),
    "needs-input": (13, "needs_human", "session_needs_input", "session_needs_input", {}),
    "exited-unreported": (14, "session_ended", "session_unreported", "session_unreported",
                          {"outcome": "exited-unreported"}),
    "killed": (15, "session_ended", "session_killed", "session_killed", {"outcome": "killed"}),
    "timeout": (16, "session_ended", "session_timeout", "session_timeout", {"outcome": "timeout"}),
    "lost": (17, "session_ended", "session_lost", "session_lost", {"outcome": "lost"}),
    "failed": (18, "session_ended", "session_failed", "session_failed", {"outcome": "failed"}),
    "vetoed": (12, "failed", "session_not_started", "session_not_started", {"outcome": "vetoed"}),
    "escalated": (13, "needs_human", "hook_escalated", "hook_escalated", {}),
    "not-started": (12, "failed", "session_not_started", "session_not_started", {}),
}  # fmt: skip


@pytest.mark.parametrize("token", list(EXEC_ROWS))
def test_every_outcome_row_maps_to_its_exit_reason_and_state(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], token: str
) -> None:
    exit_code, code, reason, stored, extra = EXEC_ROWS[token]
    fake.outcome("exec", token)
    status, doc, _ = propose(capsys, work)
    pid = doc["proposals"][0]["id"]
    err = doc["error"]
    assert (status, err["code"], err["details"]["reason"]) == (exit_code, code, reason)
    for key, value in extra.items():
        assert err["details"][key] == value
    if code == "session_ended":
        assert err["details"]["proposal_id"] == pid
    if code == "failed":
        assert err["details"]["retryable"] is True
    assert doc["proposals"][0]["state"] == "failed" and doc["proposals"][0]["reason"] == stored
    assert seam.seen == [] and lease_count() == 0 and slots() == 1
    assert row("csession_id, runs") == (ID, 1)
    assert not outcome_file(pid).exists()
    (closed,) = run_rows()
    assert closed[:3] == (1, "draft", ID) and closed[3] != "open" and closed[4] == token
    # a failed row's session is forgotten (purged), never kept
    assert steps(fake)[-1] == "forget" and "--purge" in argv_of(fake, "forget")
    assert argv_of(fake, "forget")[:2] == ["forget", ID]


def test_the_escalation_message_names_the_way_on(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.outcome("exec", "escalated")
    _, doc, _ = propose(capsys, work)
    assert "propose --again" in doc["error"]["message"]
    assert "--override-escalation" in doc["error"]["message"]


def test_a_launch_phase_exit_13_is_hook_escalated_not_session_blocked(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.outcome("exec", "escalated")
    _, doc, _ = propose(capsys, work)
    assert doc["error"]["details"]["reason"] == "hook_escalated"


@pytest.mark.parametrize("code", [1, 2, 10, 20, 21, 12, 3, 99, 130])
def test_any_other_exec_exit_is_claude_session_error(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    if code == 12:
        fake.script(
            "claude-session",
            "exec",
            {"exit": 12, "raw": '{"error": {"code": "failed", "message": "x"}}'},
        )
    elif code in (3, 99, 130):
        fake.script("claude-session", "exec", {"exit": code, "raw": ""})
    else:
        fake.fail("claude-session", "exec", code=code)
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert doc["error"]["details"]["retryable"] is True
    assert doc["proposals"][0]["reason"] == "claude_session_error"
    assert seam.seen == [] and lease_count() == 0
    assert "stop" in steps(fake)  # no consistent outcome: the exact session id is stopped


@pytest.mark.parametrize(
    "raw",
    [
        "", "not json", "[]", "null", "{}", "{" * 5000,
        json.dumps({**fakedocs.outcome(1, "done"), "csession_id": "cs-bcdefghi"}),
        json.dumps({**fakedocs.outcome(1, "done"), "run": 2}),
        json.dumps({**fakedocs.outcome(1, "done"), "exit_code": 1}),
        json.dumps({**fakedocs.outcome(1, "done"), "outcome": "failed"}),
        json.dumps({**fakedocs.outcome(1, "done"), "report": None}),
        json.dumps({**fakedocs.outcome(1, "done"), "state": "killed"}),
        json.dumps({**fakedocs.outcome(1, "done"), "phase": "launch"}),
        json.dumps({**fakedocs.outcome(1, "done"), "end_reason": "bogus"}),
        json.dumps({**fakedocs.outcome(1, "done"), "end_reason": "hook_veto"}),
    ],
)  # fmt: skip
def test_an_unparseable_or_inconsistent_outcome_is_claude_session_error(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    fake.script("claude-session", "exec", {"raw": raw})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert seam.seen == []


def test_an_outcome_whose_exit_code_differs_from_the_process_exit_is_refused(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = json.dumps(fakedocs.outcome(1, "failed"))
    fake.script("claude-session", "exec", {"raw": raw, "exit": 0})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"


def test_an_exec_that_cannot_start_is_session_not_started(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    spy.answers["exec"] = not_started
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "session_not_started"
    assert "stop" in steps(fake)  # the pending run is cancelled


def test_the_outcome_file_is_read_when_stdout_is_empty(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    pid_holder: list[str] = []

    def answer(argv: list[str]) -> gateway.CallResult:
        path = argv[argv.index("--outcome-file") + 1]
        pid_holder.append(path)
        Path(path).write_text(json.dumps(fakedocs.outcome(1, "failed")))
        os.chmod(path, 0o600)
        return gateway.CallResult(tuple(argv), 18, "", "")

    spy.answers["exec"] = answer
    status, doc, _ = propose(capsys, work)
    assert status == 18 and doc["error"]["details"]["reason"] == "session_failed"
    assert len(pid_holder) == 1
    assert not Path(pid_holder[0]).exists()


def test_a_leftover_outcome_file_is_removed_before_a_run_starts(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from self_improve import statedir

    code, doc, _ = propose(capsys, work)
    assert code == 0
    pid = doc["proposals"][0]["id"]
    state = statedir.ensure_state_dir()
    leftover = Path(session.outcome_path(state, pid))
    leftover.write_text(json.dumps(fakedocs.outcome(1, "done")))
    session._clear_outcome_file(state, pid)
    assert not leftover.exists()
    session._clear_outcome_file(state, pid)  # absent: fine


# --- start failures ---------------------------------------------------------------------------


def test_launch_failed_stores_the_session_id_from_the_envelope(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.fail("claude-session", "start", code=12)
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "session_not_started"
    assert doc["proposals"][0]["reason"] == "session_not_started"
    assert row("csession_id, runs") == (ID, 1)
    assert run_rows() == [(1, "draft", ID, "not-started", "not-started", "claude_not_found")]
    assert "exec" not in steps(fake) and steps(fake)[-1] == "forget"
    assert lease_count() == 0 and slots() == 1


@pytest.mark.parametrize("code", [1, 2, 10, 20, 21])
def test_any_other_start_failure_is_claude_session_error(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    fake.fail("claude-session", "start", code=code)
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert "exec" not in steps(fake) and row("csession_id") == (None,)


@pytest.mark.parametrize(
    "doc",
    [
        {"csession_id": "cs-ABCDEFGH"},
        {"csession_id": "cs-abcdefgh\n"},
        {"csession_id": "../../etc/passwd"},
        {"csession_id": "cs-abc\u0000defgh"},
        {"csession_dir": "relative"},
        {"argv": ["/bin/sh", "-c", "touch /tmp/pwned"]},
        {"argv": ["/x/claude-session", "exec", "--session-id", "cs-bcdefghi", "--run", "1"]},
        {"run": 0},
    ],
)  # fmt: skip
def test_an_untrustworthy_start_document_runs_nothing(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], doc: Any,
    spy: Spy,
) -> None:  # fmt: skip
    fake.script("claude-session", "start", {"doc": doc})
    status, out, _ = propose(capsys, work)
    assert status == 12 and out["error"]["details"]["reason"] == "claude_session_error"
    assert spy.of("exec") == []
    assert all("/bin/sh" not in c[0] for c in spy.calls)


def test_a_start_document_that_is_not_json_or_is_truncated(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    fake.script("claude-session", "start", {"raw": "{"})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"


def test_start_output_over_the_cap_is_a_failed_call(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    real = session._call

    def capped(argv: list[str], timeout: float, hb: Any, **kw: Any) -> gateway.CallResult:
        if "start" in argv[:2] and "--dry-run" not in argv:
            return gateway.run(argv, timeout=timeout, max_output=100)
        return real(argv, timeout, hb, **kw)

    monkeypatch.setattr(session, "_call", capped)
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert "exec" not in steps(fake)


def test_a_start_that_times_out_is_claude_session_error(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "START_TIMEOUT", 0.4)
    fake.script("claude-session", "start", {"delay": 3})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert "exec" not in steps(fake)


def test_a_start_that_cannot_run_is_session_not_started(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    spy.answers["start"] = not_started
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "session_not_started"
    assert doc["error"]["details"]["retryable"] is True


def test_a_session_directory_other_than_the_planned_one_is_never_adopted(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("claude-session", "start", {"doc": {"csession_dir": "/elsewhere/cs-abcdefgh"}})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "launch_settings_mismatch"
    assert doc["proposals"][0]["reason"] == "session_not_started"
    assert "exec" not in steps(fake) and "stop" in steps(fake)
    assert argv_of(fake, "stop") == ["stop", ID, "--grace", "5s", "--json"]
    assert row("csession_id") == (ID,)


def test_a_run_number_other_than_the_staged_one_is_never_adopted(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = fakedocs.start_doc(2)
    fake.script("claude-session", "start", {"doc": doc})
    status, out, _ = propose(capsys, work)
    assert status == 12 and out["error"]["details"]["reason"] == "claude_session_error"
    assert "exec" not in steps(fake) and "stop" in steps(fake)
    assert row("csession_id, runs") == (ID, 2)


# --- the deadline and signals -----------------------------------------------------------------


def test_the_deadline_stops_the_exec_child_then_the_exact_session(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, spy: Spy,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "deadline_seconds", lambda _launch: 0.6)
    monkeypatch.setattr(session, "KILL_WAIT", 1.0)
    fake.script("claude-session", "exec", {"delay": 8})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert doc["proposals"][0]["reason"] == "claude_session_error"
    assert argv_of(fake, "stop") == ["stop", ID, "--grace", "5s", "--json"]
    assert steps(fake).index("stop") > steps(fake).index("exec")
    ((_, kw),) = spy.of("exec")
    assert kw["grace"] == 1.0  # gateway signals the group it started, never anything else
    assert seam.seen == [] and lease_count() == 0


def test_a_signal_during_the_run_stops_the_session_and_fails_the_row_interrupted(
    fake: FakeScript, seam: Seam, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    count = []

    def renew(_db: Any, lease: Any) -> Any:
        count.append(1)
        if len(count) == 3:
            raise sigexit.SignalExit(143)
        return lease

    monkeypatch.setattr(leases, "renew", renew)
    fake.script("claude-session", "exec", {"delay": 8})
    path = skill(work)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 143
    assert not list((Path(os.environ["XDG_STATE_HOME"]) / "self-improve" / "outcomes").iterdir())
    assert row("state, reason, csession_id") == ("failed", "interrupted", ID)
    assert argv_of(fake, "stop") == ["stop", ID, "--grace", "5s", "--json"]
    assert steps(fake).index("stop") > steps(fake).index("exec")
    assert "forget" in steps(fake)
    assert lease_count() == 0 and slots() == 1 and seam.seen == []
    assert run_rows()[0][3] != "open"


def test_an_unexpected_error_after_the_start_stops_the_session_and_fails_the_row(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    def boom(_argv: list[str]) -> gateway.CallResult:
        raise RuntimeError("bug")

    spy.answers["exec"] = boom
    status, doc, _ = propose(capsys, work)
    assert status == 1 and doc["proposals"][0]["reason"] == "session_not_started"
    assert "stop" in steps(fake)
    assert argv_of(fake, "stop")[1] == ID


# --- collecting a done run --------------------------------------------------------------------


STATUS_BREAKS = [
    {"run": {"sandbox_active": False}},
    {"run": {"sandbox_active": None}},
    {"current_run": 2},
    {"state": "working"},
    {"run": {"mode": "interactive"}},
    {"run": {"report": None, "outcome": None, "end_reason": None, "state": "working",
             "exit_code": None}},
    {"run": {"report": {"artifact": {"sha256": "1" * 64}}}},
    {"run": {"run": 2}},
    {"csession_id": "cs-bcdefghi"},
]  # fmt: skip


@pytest.mark.parametrize("change", STATUS_BREAKS)
def test_a_done_run_whose_status_does_not_agree_is_never_read(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], change: Any
) -> None:
    fake.script("claude-session", "status", {"doc": change})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert seam.seen == []
    assert doc["proposals"][0]["state"] == "failed" and lease_count() == 0


NO_ARTIFACT = [
    (  # implicit: both reports name the artifact, the status says implicit
        {"run": {"report": {"implicit": True, "summary": None, "artifact": {"name": "result.md"}}}},
        {"report": {"artifact": {"name": "result.md"}}},
    ),
    (  # no artifact on either side
        {"run": {"report": {"artifact": None}}},
        {"report": {"artifact": None}},
    ),
]  # fmt: skip


@pytest.mark.parametrize("status_change, exec_change", NO_ARTIFACT)
def test_an_implicit_report_or_a_missing_artifact_reaches_the_step_as_no_artifact(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    status_change: Any, exec_change: Any,
) -> None:  # fmt: skip
    fake.script("claude-session", "status", {"doc": status_change})
    fake.script("claude-session", "exec", {"doc": exec_change})
    propose(capsys, work)
    (_, _, got) = seam.seen[0]
    assert got.implicit is True
    assert got.artifact is None


ONE_SIDED = [
    ("status", {"run": {"report": {"artifact": None}}}),
    ("exec", {"report": {"artifact": None}}),
    ("status", {"run": {"report": {"artifact": {"name": "other.json"}}}}),
]  # fmt: skip


@pytest.mark.parametrize("target, change", ONE_SIDED)
def test_an_artifact_on_one_side_only_or_with_another_name_is_never_read(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    target: str, change: Any,
) -> None:  # fmt: skip
    if target == "status":
        fake.script("claude-session", "status", {"doc": change})
    else:
        fake.script("claude-session", "exec", {"doc": change})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "claude_session_error"
    assert seam.seen == []


@pytest.mark.parametrize("raw", ["", "nope", "{}"])
def test_a_status_that_cannot_be_read_means_the_artifact_is_not_read(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    fake.script("claude-session", "status", {"raw": raw})
    status, doc, _ = propose(capsys, work)
    assert status == 12 and seam.seen == []


def test_a_failing_status_call_means_the_artifact_is_not_read(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.fail("claude-session", "status", code=1)
    status, doc, _ = propose(capsys, work)
    assert status == 12 and seam.seen == []


def test_a_sandbox_that_is_off_is_fine_when_it_is_not_required(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    isolated_environment: Path,
) -> None:  # fmt: skip
    from .test_draft import good_doc, make_launch
    from .test_propose import write_config

    write_config(isolated_environment, "draft:\n  sandbox: preferred\n")
    launch = make_launch(sandbox="preferred")
    fake.script("claude-session", "start_dry_run", {"doc": good_doc(launch)})
    fake.script("claude-session", "status", {"doc": {"run": {"sandbox_active": False}}})
    status, _doc, _ = propose(capsys, work)
    assert status == 0 and len(seam.seen) == 1


def test_the_default_artifact_step_fails_the_row_closed_and_forgets_the_session(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, doc, _ = propose(capsys, work)
    assert status == 12 and doc["error"]["details"]["reason"] == "artifact_invalid"
    assert doc["proposals"][0]["state"] == "failed"
    assert steps(fake)[-1] == "forget" and lease_count() == 0 and slots() == 1


def test_a_target_that_cannot_be_staged_fails_the_row_before_any_session(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from self_improve import prepare

    def refuse(_prepared: Any, **_kw: Any) -> Any:
        raise prepare.refused_error("contains_secret")

    monkeypatch.setattr(staging, "stage_prepared", refuse)
    status, doc, _ = propose(capsys, work)
    assert status == 20 and doc["error"]["details"]["rule"] == "contains_secret"
    assert doc["proposals"][0]["state"] == "failed"
    assert doc["proposals"][0]["reason"] == "session_not_started"
    assert "start" not in steps(fake) and lease_count() == 0


def test_a_failure_stores_the_cost_of_the_run_when_status_has_it(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.outcome("exec", "failed")
    propose(capsys, work)
    assert row("cost_usd, num_turns") == (0.01, 3)


def test_the_cleanup_never_blocks_the_result(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.outcome("exec", "failed")
    fake.fail("claude-session", "forget", code=12)
    status, doc, _ = propose(capsys, work)
    assert status == 18 and doc["proposals"][0]["reason"] == "session_failed"
    assert csdocs.SESSION_ID_RE.fullmatch(ID)
    assert "forget" in steps(fake)


def test_each_call_has_its_documented_timeout_and_a_bounded_output(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy
) -> None:
    fake.outcome("exec", "failed")
    propose(capsys, work)
    timeouts = {spy.step(a): kw["timeout"] for a, kw in spy.calls if spy.step(a) != "other"}
    assert timeouts["start"] == 120.0 and timeouts["status"] == 60.0
    assert timeouts["stop" if "stop" in timeouts else "forget"] == 60.0
    assert timeouts["forget"] == 60.0
    for argv, kw in spy.calls:
        assert kw.get("max_output") is not None, argv


def test_a_second_signal_during_the_abort_still_closes_the_run_and_forgets_the_session(
    fake: FakeScript, seam: Seam, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    count: list[int] = []

    def renew(_db: Any, lease: Any) -> Any:
        count.append(1)
        if len(count) == 3:
            raise sigexit.SignalExit(143)
        if "stop" in steps(fake):
            raise sigexit.SignalExit(130)  # the second signal, while stop runs
        return lease

    monkeypatch.setattr(leases, "renew", renew)
    fake.script("claude-session", "exec", {"delay": 8})
    fake.script("claude-session", "stop", {"delay": 5})
    path = skill(work)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 130
    assert run_rows()[0][3] != "open"
    assert "forget" in steps(fake)
    assert lease_count() == 0 and seam.seen == []


def test_a_lease_taken_over_during_the_abort_writes_nothing(
    fake: FakeScript, seam: Seam, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    count: list[int] = []

    def renew(_db: Any, lease: Any) -> Any:
        count.append(1)
        if len(count) == 3:
            raise sigexit.SignalExit(143)
        return None if "stop" in steps(fake) else lease

    monkeypatch.setattr(leases, "renew", renew)
    fake.script("claude-session", "exec", {"delay": 8})
    fake.script("claude-session", "stop", {"delay": 5})
    path = skill(work)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 143
    assert run_rows()[0][3] == "open" and "forget" not in steps(fake)


def test_a_lease_taken_over_during_the_deadline_stop_writes_nothing(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "deadline_seconds", lambda _launch: 0.6)
    monkeypatch.setattr(session, "KILL_WAIT", 1.0)
    monkeypatch.setattr(leases, "RENEW_SECONDS", 0.2)
    real = leases.renew
    monkeypatch.setattr(
        leases, "renew", lambda db, lease: None if "stop" in steps(fake) else real(db, lease)
    )
    fake.script("claude-session", "exec", {"delay": 8})
    fake.script("claude-session", "stop", {"delay": 5})
    code, doc, _ = propose(capsys, work)
    assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
    assert run_rows()[0][3] == "open" and "forget" not in steps(fake)
    assert row("state") == ("drafting",)


def test_a_signal_between_the_commit_and_the_recorded_flag_still_closes_the_run(
    fake: FakeScript, seam: Seam, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Hit(session._Progress):
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "recorded" and value is True:
                raise sigexit.SignalExit(143)
            super().__setattr__(name, value)

    monkeypatch.setattr(session, "_Progress", Hit)
    path = skill(work)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 143
    assert run_rows()[0][3] != "open"
    assert "exec" not in steps(fake) and "stop" in steps(fake)


MARK = "MARKER-8c1f-never-echoed"


def _everything_stored() -> str:
    """The database dump and every file below the state directory (the log included)."""
    parts: list[str] = []
    with store.open_store() as db:
        parts += [line for line in db.conn.iterdump()]
    root = Path(os.environ["XDG_STATE_HOME"])
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink() and path.suffix not in (".db", ".sqlite"):
            parts.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(parts)


def _marked(doc: dict[str, Any]) -> dict[str, Any]:
    return {"message": MARK, "report": {"reason": MARK, "summary": MARK}, **doc}


@pytest.mark.parametrize("scenario", ["outcome", "done", "start-envelope", "exec-envelope"])
def test_text_claude_session_prints_is_never_echoed_or_stored(
    fake: FakeScript, seam: Seam, work: Path, capsys: pytest.CaptureFixture[str], scenario: str
) -> None:
    status_doc = {"run": {"message": MARK, "report": {"reason": MARK, "summary": MARK}}}
    envelope = {"error": {"message": MARK, "hint": MARK}}
    fake.script("claude-session", "status", {"doc": status_doc, "stderr": MARK})
    if scenario == "outcome":
        fake.script(
            "claude-session", "exec",
            {"outcome": "failed", "doc": _marked({}), "stderr": MARK},
        )  # fmt: skip
    elif scenario == "start-envelope":
        fake.script("claude-session", "start", {"exit": 12, "doc": envelope, "stderr": MARK})
    elif scenario == "exec-envelope":
        fake.script("claude-session", "exec", {"exit": 20, "doc": envelope, "stderr": MARK})
    else:
        fake.script("claude-session", "exec", {"doc": _marked({}), "stderr": MARK})
    capsys.readouterr()
    path = skill(work)
    main(["propose", RETRO, "--candidate", "c1", "--target", str(path), "--json"])
    out = capsys.readouterr()
    assert MARK not in out.out and MARK not in out.err
    assert MARK not in _everything_stored()
    # the scripted text really was printed by the fake, so the check is not vacuous
    assert any(c["step"] in ("status", "exec", "start") for c in fake.calls("claude-session"))
