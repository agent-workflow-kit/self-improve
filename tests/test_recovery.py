# ruff: noqa: F811, F401
"""Recovery of drafting sessions (issue #28): a ``drafting`` row whose lease expired and a
``ready`` or ``no_change`` row with an open edit run, settled by the stored session id.

A crash is real code up to the kill point: the call that "dies" raises ``Crash`` (a
``BaseException`` that no ``except Exception`` catches) and the handlers a dead process could not
run (``_abort``, ``_fail_row``, ``_fail_interrupted``, ``_finish``) are switched off, so the store
holds what a ``kill -9`` at that point would leave. The lease then expires on the injected clock
and a later command recovers it. The session side is the fake claude-session (``tests/fakebin``).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from self_improve import (
    apply,
    artifact,
    csdocs,
    gateway,
    hooks,
    leases,
    proposals,
    recovery,
    retention,
    session,
    store,
)
from self_improve.cli import main
from self_improve.commands import cmd_propose

from . import schemacheck
from .fakemod import fake as fakedocs
from .fakes import FakeScript
from .test_artifact import GOOD_PAIRS, MARKER, TEXT, sha
from .test_proposals import Clock, clock  # noqa: F401
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    candidate,
    fake,
    modes,
    set_candidates,
    skill,
    work,
    write_config,
)
from .test_session import ID, Spy, row, run_rows, steps  # noqa: F401


class Crash(BaseException):
    """The process dies here (nothing after this point runs)."""


@pytest.fixture
def dead(monkeypatch: pytest.MonkeyPatch) -> None:
    """A killed process runs no cleanup handler."""
    nothing = lambda *a, **k: None  # noqa: E731
    monkeypatch.setattr(session, "_abort", nothing)
    monkeypatch.setattr(cmd_propose, "_fail_row", nothing)
    monkeypatch.setattr(artifact, "_fail_interrupted", nothing)
    monkeypatch.setattr(session, "_finish", nothing)


def kill_at(monkeypatch: pytest.MonkeyPatch, step: str, *, after: bool = False) -> None:
    """The process dies in the claude-session call ``step`` (``after``: once it returned)."""
    real = gateway.run

    def wrapper(argv: list[str], **kw: Any) -> gateway.CallResult:
        name = Spy.step(argv)
        if name == step and not after:
            raise Crash
        got = real(argv, **kw)
        if name == step:
            raise Crash
        return got

    monkeypatch.setattr(gateway, "run", wrapper)


def propose_and_die(work: Path, work_name: str = "demo", text: str = TEXT) -> tuple[Path, str]:
    """Run ``propose`` until the patched call kills it; returns the target and the proposal id."""
    path = skill(work, work_name, text)
    with pytest.raises(Crash):
        main(["propose", RETRO, "--candidate", "c1", "--target", str(path), "--json"])
    with store.open_store() as db:
        (pid,) = [r[0] for r in db.conn.execute("SELECT id FROM proposals")]
    return path, pid


def lease_expires(clock: Clock) -> None:
    clock.advance(leases.EXPIRY_SECONDS + 60)


def recover(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any, str]:
    """Any state-changing command recovers first; ``prune`` shows the recoveries."""
    capsys.readouterr()
    code = main([*(argv or ("prune",)), "--json"])
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out.strip() else None), out.err


def real_labels(pid: str) -> list[str]:
    """The labels a real ``status`` shows: all of them, sorted, with ``kind=improve``."""
    return sorted(["kind=improve", "owner=self-improve", f"proposal={pid}", f"retro={RETRO}"])


def status_script(fake: FakeScript, pid: str, *specs: dict[str, Any]) -> None:
    labelled = []
    for spec in specs:
        doc = dict(spec.get("doc", {}))
        doc.setdefault("labels", real_labels(pid))
        labelled.append({**spec, "doc": doc})
    fake.script("claude-session", "status", *labelled)


STARTING = {
    "doc": {"state": "starting", "live": True, "pending": True,
            "run": {"state": "starting", "outcome": None, "end_reason": None, "report": None,
                    "exit_code": None, "ended_at": None, "pending": True}},
}  # fmt: skip
WORKING = {
    "doc": {"state": "working", "live": True,
            "run": {"state": "working", "outcome": None, "end_reason": None, "report": None,
                    "exit_code": None, "ended_at": None}},
}  # fmt: skip
KILLED = {
    "doc": {"state": "killed", "live": False,
            "run": {"state": "killed", "outcome": "killed", "end_reason": "stopped",
                    "report": None, "exit_code": 15}},
}  # fmt: skip


def artifact_report(tmp: Path, pid: str, **change: Any) -> dict[str, Any]:
    """A real frozen artifact for the run recorded on the row, as ``status`` would report it."""
    with store.open_store() as db:
        token, target_sha = db.conn.execute(
            "SELECT run_token, target_sha256 FROM runs WHERE proposal_id = ?", (pid,)
        ).fetchone()
    doc: dict[str, Any] = {
        "proposal_id": pid, "run_token": token, "target_sha256": target_sha, "marker": MARKER,
        "outcome": "edit", "rationale": "The body is vague.", "replacements": GOOD_PAIRS,
    }  # fmt: skip
    doc.update(change)
    data = json.dumps(doc).encode()
    path = tmp / "proposal.json"
    path.write_bytes(data)
    return {"name": "proposal.json", "path": str(path), "sha256": sha(data), "size": len(data)}


def finished_with(artifact_doc: dict[str, Any]) -> dict[str, Any]:
    return {"doc": {"run": {"report": {"artifact": artifact_doc}}}}


def csteps(fake: FakeScript, since: int = 0) -> list[str]:
    return [c["step"] for c in fake.calls("claude-session")[since:]]


def calls_so_far(fake: FakeScript) -> int:
    return len(fake.calls("claude-session"))


def state_row() -> tuple[Any, ...]:
    return row("state, reason")


# --- the store keeps what recovery needs --------------------------------------------------------


def test_the_run_record_stores_the_staged_target_hash(
    fake: FakeScript, work: Path, dead: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill_at(monkeypatch, "exec")
    path, pid = propose_and_die(work)
    with store.open_store() as db:
        stored = db.conn.execute(
            "SELECT target_sha256, state, csession_id FROM runs WHERE proposal_id = ?", (pid,)
        ).fetchone()
    assert tuple(stored) == (sha(TEXT.encode()), "open", ID)


def test_migration_five_is_additive_and_lists_its_objects(
    isolated_environment: Path,
) -> None:
    (isolated_environment / ".local").chmod(0o700)
    with store.open_store() as db:
        assert db.version >= 5
        runs = {r[1] for r in db.conn.execute("PRAGMA table_info(runs)")}
        cleanup = {r[1] for r in db.conn.execute("PRAGMA table_info(session_cleanup)")}
    assert "target_sha256" in runs
    assert cleanup == {"proposal_id", "csession_id", "result", "done_at"}


# --- a kill at each point of a first draft ----------------------------------------------------


def test_a_kill_after_the_row_insert_leaves_nothing_to_stop(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "start")
    _, pid = propose_and_die(work)
    assert row("state, csession_id, runs") == ("drafting", None, 0)
    lease_expires(clock)
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0
    assert state_row() == ("failed", "runner_lost")
    assert doc["recoveries"] == [
        {"attempt_id": None, "proposal_id": pid, "kind": "draft", "result": "runner_lost"}
    ]
    assert csteps(fake, before) == []  # no session id is stored: nothing is known, nothing called


def recover_without_kill(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, Any, str]:
    """The next command runs in a new process: the kill patch is gone."""
    real = _REAL["run"]
    monkeypatch.setattr(gateway, "run", real)
    return recover(capsys, *argv)


_REAL = {"run": gateway.run}


def test_a_kill_after_start_returned_before_the_id_was_stored_is_the_orphan_case(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "start", after=True)
    _, pid = propose_and_die(work)
    assert row("state, csession_id, runs") == ("drafting", None, 0)  # start ran, nothing stored
    lease_expires(clock)
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", "runner_lost")
    assert csteps(fake, before) == []  # documented residual risk: no label lookup, no forget


def test_a_kill_after_the_id_was_stored_stops_a_pending_session_before_failing(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    assert row("state, csession_id, runs") == ("drafting", ID, 1)
    assert run_rows() == [(1, "draft", ID, "open", None, None)]
    lease_expires(clock)
    status_script(fake, pid, STARTING, KILLED)  # stop cancels the pending run
    fake.script("claude-session", "stop", {"variant": "canceled"})
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0 and state_row() == ("failed", "runner_lost")
    assert csteps(fake, before) == ["status", "stop", "status", "forget"]
    stop = [c for c in fake.calls("claude-session")[before:] if c["step"] == "stop"][0]
    assert stop["argv"] == ["stop", ID, "--grace", "5s", "--json"]
    assert run_rows() == [(1, "draft", ID, "killed", "killed", "stopped")]
    assert doc["recoveries"][0]["result"] == "runner_lost"
    assert doc["removed"]["sessions"] == 1  # the forget of recovery is counted by prune
    schemacheck.assert_valid(doc, "cli/prune.json")


def test_a_kill_during_the_exec_stops_the_running_session_before_collecting(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec", after=True)  # the exec ran and ended, the process died unseen
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, WORKING, KILLED)
    fake.script("claude-session", "stop", {"variant": "orphan"})  # a dead wrapper, a live child
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    names = csteps(fake, before)
    assert names.index("stop") < names.index("forget") and names[0] == "status"
    (stop,) = [c for c in fake.calls("claude-session")[before:] if c["step"] == "stop"]
    assert stop["argv"] == ["stop", ID, "--grace", "5s", "--json"]
    assert state_row() == ("failed", "runner_lost") and "exec" not in names


def test_a_kill_after_the_artifact_was_reported_validates_and_stores_it(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    assert state_row() == ("drafting", None)
    assert run_rows()[0][3:] == ("exited", "done", "normal")  # the run was closed, nothing else
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0 and state_row() == ("ready", None)
    assert doc["recoveries"] == [
        {"attempt_id": None, "proposal_id": pid, "kind": "draft", "result": "ready"}
    ]
    assert csteps(fake, before) == ["status"]  # a finished run is not stopped; ready keeps it
    assert row("outcome, revision, runs, cost_usd, num_turns") == ("edit", 1, 1, 0.01, 3)
    stored = row("replacements, pre_sha256, post_sha256, plan_sha256")
    assert json.loads(stored[0]) == GOOD_PAIRS and stored[1] == sha(TEXT.encode())
    assert stored[2] == sha(TEXT.replace("Body.", "Better body.").encode())
    assert stored[3] is not None


def test_a_recovered_no_change_is_stored_and_keeps_the_session(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(
        fake, pid,
        finished_with(artifact_report(tmp_path, pid, outcome="no_change", replacements=[])),
    )  # fmt: skip
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("no_change", None) and doc["recoveries"][0]["result"] == "no_change"
    assert "forget" not in csteps(fake, before)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"run_token": "x" * 16}, "identity_mismatch"),
        ({"marker": "not the marker"}, "marker_mismatch"),
        ({"replacements": [{"old": "absent text", "new": "x"}]}, "invalid_edit"),
        ({"rationale": ""}, "artifact_invalid"),
    ],
)
def test_a_recovered_artifact_that_fails_validation_is_failed_with_its_reason(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path, change: dict[str, Any], reason: str,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid, **change)))
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", reason)
    assert doc["recoveries"][0]["result"] == "failed"
    assert csteps(fake, before)[-1] == "forget"  # a failed row keeps no session


def test_a_target_that_changed_since_the_run_staged_is_stale(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    path, pid = propose_and_die(work)
    lease_expires(clock)
    path.write_text(TEXT + "An edit made while the tool was dead.\n")
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("stale", None) and doc["recoveries"][0]["result"] == "stale"


def test_a_changed_target_is_stale_before_any_other_validation_failure(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    """Documented order: the stored staged hash is compared first, so a changed target is
    ``stale`` even when the artifact would also fail an earlier step (here the marker)."""
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    path, pid = propose_and_die(work)
    lease_expires(clock)
    path.write_text(TEXT + "An edit made while the tool was dead.\n")
    spec = finished_with(artifact_report(tmp_path, pid, marker="not the marker"))
    status_script(fake, pid, spec)
    recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("stale", None)


def test_a_marker_of_the_configured_skill_is_accepted_by_recovery(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    """The ``--skill`` flag of the dead call is not stored: the bundled skill's and the configured
    skill's markers are both accepted."""
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    write_config(
        Path(os.environ["HOME"]), "draft:\n  skill: acme:rewrite\n  skill_marker: CONFIGURED\n"
    )
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid, marker="CONFIGURED")))
    recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("ready", None)


def test_a_gone_target_is_stale_too(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    path, pid = propose_and_die(work)
    lease_expires(clock)
    path.unlink()
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    assert recover_without_kill(monkeypatch, capsys)[0] == 0
    assert state_row() == ("stale", None)


def test_a_finished_run_without_a_done_report_is_runner_lost(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec", after=True)
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, KILLED)  # finished, not done: nothing to stop, nothing to validate
    before = calls_so_far(fake)
    recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", "runner_lost") and "stop" not in csteps(fake, before)


def test_a_sandbox_that_was_not_active_is_never_read_when_required(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    spec = finished_with(artifact_report(tmp_path, pid))
    spec["doc"]["run"]["sandbox_active"] = False
    status_script(fake, pid, spec)
    recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", "runner_lost")


# --- ownership, liveness of the row, idempotence ------------------------------------------------


@pytest.mark.parametrize(
    "labels",
    [[], ["owner=self-improve"], ["owner=other", "proposal={pid}"],
     ["owner=self-improve", "proposal=sp-zzzzzzzz"]],
)  # fmt: skip
def test_a_label_mismatch_refuses_to_touch_the_session(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], labels: list[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    spec = {"doc": {**WORKING["doc"], "labels": [x.format(pid=pid) for x in labels]}}
    fake.script("claude-session", "status", spec)
    before = calls_so_far(fake)
    recover_without_kill(monkeypatch, capsys)
    names = csteps(fake, before)
    assert "stop" not in names and "forget" not in names and "exec" not in names
    assert state_row() == ("failed", "runner_lost")
    assert run_rows()[0][3] == "unknown"  # the run record is closed without a claim


def test_a_session_claude_session_no_longer_knows_is_runner_lost_without_a_stop(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    fake.script("claude-session", "status", {"exit": 10})
    before = calls_so_far(fake)
    recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", "runner_lost")
    assert "stop" not in csteps(fake, before)


def test_an_unreadable_status_leaves_the_row_for_the_next_command(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    fake.script("claude-session", "status", {"exit": 1})
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0 and state_row() == ("drafting", None) and doc["recoveries"] == []
    assert lease_rows() == []  # the lease taken for the attempt is released
    status_script(fake, pid, STARTING, KILLED)
    recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", "runner_lost")


def test_a_stop_that_does_not_end_the_run_leaves_the_row(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, WORKING)  # still working after the stop
    fake.script("claude-session", "stop", {"exit": 12})  # not ended
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("drafting", None) and doc["recoveries"] == []


def lease_rows() -> list[tuple[Any, ...]]:
    with store.open_store() as db:
        return [tuple(r) for r in db.conn.execute("SELECT object_id FROM leases")]


def test_a_row_with_a_live_lease_is_skipped(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)  # the lease is not expired: its holder may be alive
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0 and doc["recoveries"] == [] and state_row() == ("drafting", None)
    assert csteps(fake, before) == []


def test_recovery_is_idempotent(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, STARTING, KILLED)
    recover_without_kill(monkeypatch, capsys)
    after_first = (state_row(), run_rows(), calls_so_far(fake))
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert doc["recoveries"] == [] and (state_row(), run_rows(), calls_so_far(fake)) == after_first
    assert lease_rows() == []


def test_recovery_never_calls_anything_but_claude_session(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    """No hook runs: every subprocess a recovery starts is a claude-session call, and the
    pre-draft, post-attention and accept hooks (issues #29, #36, #40) have no other way in."""
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    monkeypatch.setattr(gateway, "run", _REAL["run"])  # the next process: no kill patch
    spy = Spy(monkeypatch)
    recover(capsys)
    programs = {argv[0] for argv, _ in spy.calls}
    assert programs <= {"claude-session"}
    assert state_row() == ("ready", None)


class HookSpy:
    """Every way a hook can run: the runner functions and the shell itself."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        for name in ("run_pre", "run_pre_draft", "fire_post_attention", "_run_one"):
            monkeypatch.setattr(hooks, name, self.record(name))

    def record(self, name: str) -> Any:
        def spy(*_a: Any, **_k: Any) -> Any:
            self.calls.append(name)
            raise AssertionError(f"recovery ran a hook ({name})")

        return spy


def configured_hooks() -> None:
    write_config(
        Path(os.environ["HOME"]),
        'hooks:\n  pre-draft:\n    - cmd: "exit 1"\n  post-attention:\n    - cmd: "exit 1"\n',
    )


def test_recovery_of_a_drafting_row_runs_no_hook(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    """A recovered first draft lands in ready, no_change or failed with no hook: ``pre-draft``
    ran (or not) before the kill, and ``post-attention`` is not fired for a recovery."""
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    configured_hooks()  # configured only now: the dead run had none to fire
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    monkeypatch.setattr(gateway, "run", _REAL["run"])
    spy = HookSpy(monkeypatch)
    recover(capsys)
    assert state_row() == ("ready", None) and spy.calls == []


def test_recovery_of_a_failed_draft_runs_no_hook(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    configured_hooks()  # configured only now: the dead run had none to fire
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid, marker="nope")))
    monkeypatch.setattr(gateway, "run", _REAL["run"])
    spy = HookSpy(monkeypatch)
    recover(capsys)
    assert state_row() == ("failed", "marker_mismatch") and spy.calls == []


def test_recovery_of_an_open_edit_run_runs_no_hook(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    configured_hooks()
    edit_status(fake, KILLED)
    spy = HookSpy(monkeypatch)
    code, _, _ = recover(capsys)
    assert code == 0 and spy.calls == []
    assert edit_row.conn.execute("SELECT state FROM proposals").fetchone()[0] == "ready"


def test_a_state_change_by_another_process_wins_the_compare_and_set(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    real = _REAL["run"]

    def other_wins(argv: list[str], **kw: Any) -> gateway.CallResult:
        got = real(argv, **kw)
        if Spy.step(argv) == "status":  # while recovery reads, the row is finished elsewhere
            with store.open_store() as db, db.write() as tx:
                tx.execute("UPDATE proposals SET state = 'failed', reason = 'interrupted'")
        return got

    monkeypatch.setattr(gateway, "run", other_wins)
    code, doc, _ = recover(capsys)
    assert code == 0 and state_row() == ("failed", "interrupted") and doc["recoveries"] == []


def test_a_lease_taken_over_during_recovery_writes_nothing(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    real = _REAL["run"]

    def taken(argv: list[str], **kw: Any) -> gateway.CallResult:
        got = real(argv, **kw)
        if Spy.step(argv) == "status":
            with store.open_store() as db, db.write() as tx:
                tx.execute("UPDATE leases SET token = 'someone-else' WHERE object_id = ?", (pid,))
        return got

    monkeypatch.setattr(gateway, "run", taken)
    code, doc, _ = recover(capsys)
    assert code == 0 and state_row() == ("drafting", None) and doc["recoveries"] == []
    with store.open_store() as db:  # the new holder's lease is untouched
        assert db.conn.execute("SELECT token FROM leases").fetchall() == [("someone-else",)]


# --- double signal ----------------------------------------------------------------------------


def test_a_second_signal_while_the_row_is_failed_interrupted_is_recovered(
    fake: FakeScript, work: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """A signal during validation stores failed/interrupted while the lease is held; a second one
    inside that write leaves the row ``drafting`` with an unreleased lease (issue #27 note)."""
    from self_improve import sigexit

    def first_signal(*_a: Any) -> None:
        raise sigexit.SignalExit(130)

    monkeypatch.setattr(session, "artifact_step", artifact.artifact_step)
    monkeypatch.setattr(artifact, "judge", first_signal)
    real_transition = proposals.transition

    def second_signal(tx: Any, pid: str, event: str, **kw: Any) -> Any:
        if kw.get("reason") == "interrupted":
            raise Crash
        return real_transition(tx, pid, event, **kw)

    monkeypatch.setattr(proposals, "transition", second_signal)
    monkeypatch.setattr(session, "_finish", lambda *a, **k: None)
    path = skill(work)
    with pytest.raises(Crash):
        main(["propose", RETRO, "--candidate", "c1", "--target", str(path), "--json"])
    assert state_row() == ("drafting", None)
    monkeypatch.setattr(proposals, "transition", real_transition)
    monkeypatch.setattr(artifact, "judge", _REAL_JUDGE)
    lease_expires(clock)
    with store.open_store() as db:
        (pid,) = [r[0] for r in db.conn.execute("SELECT id FROM proposals")]
    status_script(fake, pid, {})
    code, doc, _ = recover(capsys)
    assert code == 0 and state_row()[0] == "failed"  # the fake's artifact is not on disk
    assert doc["recoveries"][0]["kind"] == "draft"


_REAL_JUDGE = artifact.judge


# --- an open edit run ---------------------------------------------------------------------------


def ready_with_open_edit(db: store.Store, pid: str = "sp-aaaaaaaa", run: int = 2) -> None:
    from .test_proposals import raw as _raw

    _raw(db, pid, "ready", target="/t/x")
    with db.write() as tx:
        tx.execute(
            "UPDATE proposals SET csession_id = ?, runs = ?, revision = 1 WHERE id = ?",
            (ID, run, pid),
        )
        tx.execute(
            "INSERT INTO runs (proposal_id, run_number, kind, run_token, csession_id, state)"
            " VALUES (?, ?, 'draft', ?, ?, 'exited')",
            (pid, 1, "t" * 16, ID),
        )
        tx.execute(
            "INSERT INTO runs (proposal_id, run_number, kind, run_token, csession_id, state)"
            " VALUES (?, ?, 'edit', ?, ?, 'open')",
            (pid, run, "u" * 16, ID),
        )


@pytest.fixture
def edit_row(isolated_environment: Path, clock: Clock) -> Iterator[store.Store]:
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    with store.open_store() as db:
        ready_with_open_edit(db)
        clock.advance(leases.EXPIRY_SECONDS + 60)
        yield db


def edit_status(fake: FakeScript, *specs: dict[str, Any], run: int = 2) -> None:
    """Status documents of the kept session whose current run is ``run``."""
    docs = []
    for spec in specs:
        doc = dict(spec["doc"])
        doc["current_run"] = doc.get("current_run", run)
        doc["run"] = {**doc.get("run", {}), "run": doc["current_run"]}
        docs.append({"doc": doc})
    status_script(fake, "sp-aaaaaaaa", *docs)


def test_an_open_edit_run_that_finished_is_runner_lost_and_the_proposal_stays(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    edit_status(fake, KILLED)
    code, doc, _ = recover(capsys)
    assert code == 0
    assert doc["recoveries"] == [
        {"attempt_id": None, "proposal_id": "sp-aaaaaaaa", "kind": "edit", "result": "runner_lost"}
    ]
    p = edit_row.conn.execute("SELECT state, last_revision_error, runs FROM proposals").fetchone()
    assert p[0] == "ready" and p[2] == 2
    error = json.loads(p[1])
    assert error["reason"] == "runner_lost" and error["run"] == 2 and set(error) == {
        "reason", "run", "at"}  # fmt: skip
    state = edit_row.conn.execute("SELECT state FROM runs WHERE run_number = 2").fetchone()[0]
    assert state == "killed"
    assert "forget" not in csteps(fake)  # the kept session stays


def test_an_open_edit_run_that_is_running_is_stopped_first_by_its_exact_id(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    edit_status(fake, WORKING, KILLED)
    fake.script("claude-session", "stop", {"variant": "live", "doc": {"run": 2}})
    recover(capsys)
    names = csteps(fake)
    assert names[:2] == ["status", "stop"]
    (stop,) = [c for c in fake.calls("claude-session") if c["step"] == "stop"]
    assert stop["argv"] == ["stop", ID, "--grace", "5s", "--json"]


def test_a_run_claude_session_never_allocated_is_taken_back(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    edit_status(fake, {"doc": {"current_run": 1}})
    code, doc, _ = recover(capsys)
    p = edit_row.conn.execute("SELECT state, last_revision_error, runs FROM proposals").fetchone()
    assert tuple(p) == ("ready", None, 1)
    assert [r[0] for r in edit_row.conn.execute("SELECT run_number FROM runs")] == [1]
    assert "stop" not in csteps(fake)


def test_a_later_run_of_another_caller_is_never_stopped(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    edit_status(fake, {"doc": {**WORKING["doc"], "current_run": 3}})
    recover(capsys)
    assert "stop" not in csteps(fake)


def test_an_edit_run_with_a_label_mismatch_is_not_touched(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("claude-session", "status", {"doc": {**WORKING["doc"], "labels": ["owner=x"]}})
    recover(capsys)
    assert "stop" not in csteps(fake)
    assert (
        edit_row.conn.execute("SELECT state FROM runs WHERE run_number = 2").fetchone()[0] != "open"
    )


def test_an_edit_row_with_a_live_lease_is_skipped(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str], clock: Clock
) -> None:
    leases.acquire(edit_row, "sp-aaaaaaaa")
    recover(capsys)
    assert csteps(fake) == []


# --- where recovery runs ----------------------------------------------------------------------


@pytest.fixture
def lost_row(isolated_environment: Path, clock: Clock) -> Iterator[store.Store]:
    from .test_proposals import raw as _raw

    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    with store.open_store() as db:
        _raw(db, "sp-aaaaaaaa", "drafting", target="/t/x")
        leases.acquire(db, "sp-aaaaaaaa")
        clock.advance(leases.EXPIRY_SECONDS + 60)
        yield db


HUMAN = ("--yes", "--expect-plan", "a" * 64, "--actor", "human:t")


@pytest.mark.parametrize(
    "argv",
    [("prune",), ("reject", "sp-bbbbbbbb"), ("accept", "sp-bbbbbbbb", *HUMAN),
     ("undo", "sp-bbbbbbbb", *HUMAN)],
)  # fmt: skip
def test_state_changing_commands_recover_first(
    lost_row: store.Store,
    fake: FakeScript,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
) -> None:
    from .test_proposals import raw as _raw

    _raw(lost_row, "sp-bbbbbbbb", "ready", target="/t/y", cand="c2")
    recover(capsys, *argv)
    assert lost_row.conn.execute(
        "SELECT state, reason FROM proposals WHERE id = 'sp-aaaaaaaa'"
    ).fetchone()[:] == ("failed", "runner_lost")


def test_propose_recovers_first(
    lost_row: store.Store, fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = recover(capsys, "propose", RETRO, "--candidate", "c1", "--target",
                         str(skill(work)))  # fmt: skip
    assert lost_row.conn.execute(
        "SELECT state, reason FROM proposals WHERE id = 'sp-aaaaaaaa'"
    ).fetchone()[:] == ("failed", "runner_lost")


@pytest.mark.parametrize(
    "argv",
    [("prune",), ("reject", "sp-bbbbbbbb"), ("accept", "sp-bbbbbbbb"), ("undo", "sp-bbbbbbbb"),
     ("propose", RETRO, "--candidate", "c1")],
)  # fmt: skip
def test_a_dry_run_never_recovers(
    lost_row: store.Store,
    fake: FakeScript,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
) -> None:
    from .test_proposals import raw as _raw

    _raw(lost_row, "sp-bbbbbbbb", "ready", target="/t/y", cand="c2")
    recover(capsys, *argv, "--dry-run")
    assert (
        lost_row.conn.execute("SELECT state FROM proposals WHERE id = 'sp-aaaaaaaa'").fetchone()[0]
        == "drafting"
    )
    assert not {"status", "stop", "forget", "exec"} & set(csteps(fake))


def test_a_stored_session_id_that_is_not_one_is_never_passed_to_claude_session(
    lost_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with lost_row.write() as tx:
        tx.execute("UPDATE proposals SET csession_id = '--purge', runs = 1")
        tx.execute(
            "INSERT INTO runs (proposal_id, run_number, kind, run_token, csession_id, state)"
            " VALUES ('sp-aaaaaaaa', 1, 'draft', ?, '--purge', 'open')",
            ("t" * 16,),
        )
    recover(capsys)
    assert csteps(fake) == []
    assert lost_row.conn.execute("SELECT state, reason FROM proposals").fetchone()[:] == (
        "failed", "runner_lost",
    )  # fmt: skip


def test_a_row_that_raises_is_counted_and_the_others_are_still_settled(
    lost_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from .test_proposals import raw as _raw

    _raw(lost_row, "sp-bbbbbbbb", "drafting", target="/t/y", cand="c2")  # no lease row at all
    real = proposals.transition

    def flaky(tx: Any, pid: str, event: str, **kw: Any) -> Any:
        if pid == "sp-aaaaaaaa":
            raise OSError("disk")
        return real(tx, pid, event, **kw)

    monkeypatch.setattr(proposals, "transition", flaky)
    code, doc, err = recover(capsys)
    assert code == 0 and "could not be recovered" in err
    states = dict(lost_row.conn.execute("SELECT id, state FROM proposals"))
    assert states == {"sp-aaaaaaaa": "drafting", "sp-bbbbbbbb": "failed"}
    assert leases.is_live(lost_row, "sp-aaaaaaaa") is False  # the lease was released


def test_prune_renews_its_lease_between_recoveries(
    lost_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seen: list[str] = []
    real = leases.renew
    monkeypatch.setattr(
        leases, "renew", lambda d, lease: (seen.append(lease.object_id), real(d, lease))[1]
    )
    recover(capsys)
    assert "prune" in seen


def test_the_recovery_is_logged_as_a_state_entry_only(
    lost_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    recover(capsys)
    path = gateway.state_dir() / "log.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    states = [r for r in records if r["action"] == "proposal_state"]
    assert [(r["proposal_id"], r["state"], r["reason"]) for r in states] == [
        ("sp-aaaaaaaa", "failed", "runner_lost")
    ]
    assert not [r for r in records if r["action"] == "recovered"]  # that record is for applies
    for record in records:
        schemacheck.assert_valid(record, "log.json")


# --- the shared status rule -------------------------------------------------------------------


def test_status_report_is_the_one_rule_for_the_live_path_and_recovery() -> None:
    doc = fakedocs.status(1)
    ok = csdocs.parse_status(json.dumps(doc))
    kw: dict[str, Any] = {"csession_id": ID, "run": 1, "sandbox_required": True}
    assert session.status_report(ok, **kw) is not None
    assert session.status_report(ok, **{**kw, "run": 2}) is None
    assert session.status_report(ok, **{**kw, "csession_id": "cs-bcdefghi"}) is None
    doc["run"]["sandbox_active"] = False
    off = csdocs.parse_status(json.dumps(doc))
    assert session.status_report(off, **kw) is None
    assert session.status_report(off, **{**kw, "sandbox_required": False}) is not None
    doc = fakedocs.status(1)
    doc["current_run"] = 2  # a later run is another run's
    assert session.status_report(csdocs.parse_status(json.dumps(doc)), **kw) is None


# --- review round 1 ---------------------------------------------------------------------------


def test_an_unpurged_forget_of_recovery_is_counted_and_noted_by_prune(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, STARTING, KILLED)
    fake.script("claude-session", "forget", {"exit": 12})  # forgotten, purged: false
    code, doc, err = recover_without_kill(monkeypatch, capsys)
    assert doc["removed"]["sessions"] == 1 and "claude-session removes" in err
    code, doc, _ = recover(capsys)  # recorded as done: nothing more
    assert doc["removed"]["sessions"] == 0 and csteps(fake).count("forget") == 1


def test_a_gone_session_forgotten_by_recovery_is_not_counted(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, STARTING, KILLED)
    fake.script("claude-session", "forget", {"exit": 10})
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert doc["removed"]["sessions"] == 0


def test_a_finished_run_of_a_row_with_no_stored_target_hash_is_runner_lost(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    """A run recorded before migration 5 has no ``runs.target_sha256``: nothing can be replayed."""
    monkeypatch.setattr(session, "artifact_step", lambda *a: (_ for _ in ()).throw(Crash()))
    _, pid = propose_and_die(work)
    spec = finished_with(artifact_report(tmp_path, pid))
    with store.open_store() as db, db.write() as tx:
        tx.execute("UPDATE runs SET target_sha256 = NULL")
    lease_expires(clock)
    status_script(fake, pid, spec)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0 and state_row() == ("failed", "runner_lost")
    assert doc["recoveries"][0]["result"] == "runner_lost"


def test_a_live_session_of_ours_on_another_run_is_left_untouched_and_pending(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    other = {
        "doc": {**WORKING["doc"], "current_run": 2, "run": {**WORKING["doc"]["run"], "run": 2}}
    }
    status_script(fake, pid, other)
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert code == 0 and doc["recoveries"] == [] and state_row() == ("drafting", None)
    assert csteps(fake, before) == ["status"]  # nothing stopped, nothing forgotten
    assert run_rows()[0][3] == "open"


def test_a_schema_invalid_status_on_a_session_fails_the_row_without_a_stop_and_prune_retries(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    fake.script("claude-session", "status", {"doc": {"state": "no-such-state"}})
    before = calls_so_far(fake)
    code, doc, _ = recover_without_kill(monkeypatch, capsys)
    assert state_row() == ("failed", "runner_lost")
    assert "stop" not in csteps(fake, before) and "forget" not in csteps(fake, before)
    assert doc["warnings"] == ["cleanup_incomplete"]  # the ownership stays unknown: retried
    with store.open_store() as db:
        assert db.conn.execute("SELECT COUNT(*) FROM session_cleanup").fetchone()[0] == 0
    status_script(fake, pid, {})  # a valid answer with the labels
    code, doc, _ = recover(capsys)
    assert doc["removed"]["sessions"] == 1 and csteps(fake)[-1] == "forget"


def test_the_close_of_a_validated_run_is_fenced_on_the_lease(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec", after=True)  # the run ended, the process died before closing it
    _, pid = propose_and_die(work)
    assert run_rows()[0][3] == "open"
    lease_expires(clock)
    status_script(fake, pid, finished_with(artifact_report(tmp_path, pid)))
    real_judge = artifact.judge

    def stolen(*args: Any, **kw: Any) -> Any:
        got = real_judge(*args, **kw)
        with store.open_store() as db, db.write() as tx:  # taken over after the last renewal
            tx.execute("UPDATE leases SET token = 'someone-else' WHERE object_id = ?", (pid,))
        return got

    monkeypatch.setattr(gateway, "run", _REAL["run"])
    monkeypatch.setattr(artifact, "judge", stolen)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == []
    assert state_row() == ("drafting", None) and run_rows()[0][3] == "open"  # nothing written


def test_a_row_that_is_recovered_logs_a_failed_log_record_as_a_note(
    lost_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(retention, "log_entered", lambda *a, **k: False)
    code, doc, err = recover(capsys)
    assert code == 0 and apply.LOG_FAILED_NOTE in err


def test_prune_renews_its_lease_between_the_steps_of_a_recovery_row(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, STARTING, KILLED)
    seen: list[str] = []
    real = leases.renew
    monkeypatch.setattr(
        leases, "renew", lambda d, lease: (seen.append(lease.object_id), real(d, lease))[1]
    )
    counted: list[int] = []
    real_rs = recovery.recover_sessions

    def wrapped(db: Any, cfg: Any, report: Any, between: Any = None) -> None:
        start = len(seen)
        real_rs(db, cfg, report, between)
        counted.append(seen[start:].count("prune"))

    monkeypatch.setattr(recovery, "recover_sessions", wrapped)
    recover_without_kill(monkeypatch, capsys)
    # the row, then before each of status, stop, status and the forget
    assert counted and counted[0] >= 5


def test_a_prune_lease_lost_inside_a_recovery_row_stops_before_the_next_call(
    fake: FakeScript, work: Path, dead: None, clock: Clock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    kill_at(monkeypatch, "exec")
    _, pid = propose_and_die(work)
    lease_expires(clock)
    status_script(fake, pid, STARTING, KILLED)
    before = calls_so_far(fake)
    real = leases.renew
    answers = {"n": 0}

    def renew(d: Any, lease: Any) -> Any:
        if lease.object_id == "prune":
            answers["n"] += 1
            if answers["n"] > 4:  # phases and the row are fine; the next step finds it taken
                return None
        return real(d, lease)

    monkeypatch.setattr(leases, "renew", renew)
    recover_without_kill(monkeypatch, capsys)
    assert "forget" not in csteps(fake, before) and state_row() == ("drafting", None)


def two_lost_rows(db: store.Store) -> None:
    from .test_proposals import raw as _raw

    for n, pid in enumerate(("sp-aaaaaaaa", "sp-bbbbbbbb")):
        _raw(db, pid, "drafting", target=f"/t/{n}", cand=f"c{n}")
        leases.acquire(db, pid)
        with db.write() as tx:
            tx.execute("UPDATE proposals SET csession_id = ?, runs = 1 WHERE id = ?", (ID, pid))
            tx.execute(
                "INSERT INTO runs (proposal_id, run_number, kind, run_token, csession_id, state,"
                " target_sha256) VALUES (?, 1, 'draft', ?, ?, 'open', ?)",
                (pid, "t" * 16, ID, "a" * 64),
            )


@pytest.mark.parametrize("script", [{"exit": 1}, {"exit": 1, "delay": 0.2}])
def test_a_status_that_fails_is_tried_once_per_pass(
    isolated_environment: Path, clock: Clock, fake: FakeScript,
    capsys: pytest.CaptureFixture[str], script: dict[str, Any],
) -> None:  # fmt: skip
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    with store.open_store() as db:
        two_lost_rows(db)
        clock.advance(leases.EXPIRY_SECONDS + 60)
    fake.script("claude-session", "status", script)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == []
    assert csteps(fake) == ["status"]  # the second row is left pending, no call
    with store.open_store() as db:
        states = [r[0] for r in db.conn.execute("SELECT state FROM proposals ORDER BY id")]
    assert states == ["drafting", "drafting"]


# --- an open edit run of a proposal that has moved on -------------------------------------------


def test_an_open_edit_run_of_a_rejected_proposal_is_closed_and_its_files_swept(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    from .test_session_cleanup import stage_files

    with edit_row.write() as tx:
        tx.execute(
            "UPDATE proposals SET state = 'rejected', reason = 'user',"
            " finished_at = updated_at WHERE id = 'sp-aaaaaaaa'"
        )
    staged = stage_files("sp-aaaaaaaa", 2)
    edit_status(fake, KILLED)
    code, doc, _ = recover(capsys)
    assert code == 0
    assert doc["recoveries"] == [
        {"attempt_id": None, "proposal_id": "sp-aaaaaaaa", "kind": "edit", "result": "runner_lost"}
    ]
    state = edit_row.conn.execute("SELECT state FROM runs WHERE run_number = 2").fetchone()[0]
    assert state == "killed"
    assert edit_row.conn.execute("SELECT state, last_revision_error FROM proposals").fetchone()[
        :
    ] == ("rejected", None)  # the proposal is untouched
    assert not any(f.exists() for f in staged)  # the sweep of the same prune removed them
    assert doc["removed"]["sessions"] == 1 and csteps(fake)[-1] == "forget"


@pytest.mark.parametrize("state", ["failed", "stale", "refused", "undone", "applied"])
def test_an_open_edit_run_of_any_settled_proposal_is_closed(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    with edit_row.write() as tx:
        tx.execute("UPDATE proposals SET state = ? WHERE id = 'sp-aaaaaaaa'", (state,))
    edit_status(fake, KILLED)
    recover(capsys)
    got = edit_row.conn.execute("SELECT state FROM runs WHERE run_number = 2").fetchone()[0]
    assert got == "killed"


def test_a_finished_done_edit_run_is_closed_with_the_frozen_artifact_hash(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    edit_status(fake, {"doc": {}})  # the fake's default: exited, done, with its artifact
    recover(capsys)
    row = edit_row.conn.execute(
        "SELECT state, outcome, artifact_sha256 FROM runs WHERE run_number = 2"
    ).fetchone()
    assert tuple(row) == ("exited", "done", "0" * 64)
    error = json.loads(
        edit_row.conn.execute("SELECT last_revision_error FROM proposals").fetchone()[0]
    )
    assert error["reason"] == "runner_lost"  # the row has no staged target hash: not validated


def test_the_close_of_an_edit_run_of_a_moved_on_proposal_is_fenced_on_the_lease(
    edit_row: store.Store, fake: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    with edit_row.write() as tx:
        tx.execute("UPDATE proposals SET state = 'rejected', reason = 'user'")
    edit_status(fake, KILLED)
    real = gateway.run

    def taken(argv: list[str], **kw: Any) -> gateway.CallResult:
        got = real(argv, **kw)
        if Spy.step(argv) == "status":
            with store.open_store() as db, db.write() as tx:
                tx.execute(
                    "UPDATE leases SET token = 'someone-else' WHERE object_id = ?", ("sp-aaaaaaaa",)
                )
        return got

    monkeypatch.setattr(gateway, "run", taken)
    recover(capsys)
    state = edit_row.conn.execute("SELECT state FROM runs WHERE run_number = 2").fetchone()[0]
    assert state == "open"  # the new holder settles it
