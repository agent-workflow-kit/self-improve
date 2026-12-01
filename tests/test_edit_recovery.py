# ruff: noqa: F811, F401
"""Recovery of a killed revision (issue #32) and the revision cap boundaries.

A real ``propose`` drafts the proposal to ``ready``; a real ``edit`` then "dies" at a kill point
(a ``Crash`` that no ``except Exception`` catches, with the handlers a dead process could not run
switched off) and a later command recovers the row against the fake claude-session. The store
after the crash is what a ``kill -9`` at that point leaves.

Kill points of an edit revision, in order: (a) inside the resume dry run, nothing recorded;
(b) after the run is recorded, before ``resume``; (c) inside ``resume`` (the run is live);
(d) after ``resume`` returned, before the run was closed; (e) after the run was closed, before
the revision was stored.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from self_improve import artifact, gateway, leases, proposals, revise, session, store
from self_improve.cli import main

from .fakes import FakeScript
from .test_artifact import MARKER, TEXT, sha
from .test_cmd_edit import (
    NEW_PAIRS,
    columns,
    edit_cli,
    instruction,
    only,
    ready,
    revision_error,
    state_root,
    writes_revision,
)
from .test_draft import good_doc, make_launch
from .test_proposals import Clock, clock  # noqa: F401
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    candidate,
    cli,
    fake,
    modes,
    rows,
    set_candidates,
    skill,
    slots,
    work,
    write_config,
)
from .test_propose_e2e import frozen, run_propose, writes_artifact  # noqa: F401
from .test_recovery import (
    KILLED,
    WORKING,
    Crash,
    csteps,
    kill_at,
    lease_expires,
    recover,
    status_script,
)
from .test_session import (  # noqa: F401  (fixtures)
    ID,
    Spy,
    argv_of,
    leaks,
    lease_count,
    run_rows,
    spy,
    steps,
)


def die_in_edit(capsys: pytest.CaptureFixture[str], pid: str, work: Path) -> None:
    """Run ``edit`` until the patched call kills it. A killed process runs no cleanup handler
    (patched for this call only: the earlier ``propose`` needs them)."""
    nothing = lambda *a, **k: None  # noqa: E731
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(session, "_abort", nothing)
        mp.setattr(session, "_finish", nothing)
        mp.setattr(revise, "_note_interrupted", nothing)
        try:
            got = edit_cli(capsys, pid, instruction(work))
        except Crash:
            return
    raise AssertionError(got)


def edit_run_rows() -> list[tuple[Any, ...]]:
    return [r for r in run_rows() if r[1] == "edit"]


def core(t: tuple[Any, ...]) -> tuple[Any, ...]:
    """``stored`` without ``runs`` and the error."""
    return (t[0], t[1], t[3], t[4])


def stored(pid: str) -> tuple[Any, ...]:
    return columns(pid, "state, revision, runs, outcome, replacements, last_revision_error")


# --- (a) and (b): nothing was allocated -----------------------------------------------------


def test_a_kill_inside_the_resume_dry_run_leaves_nothing_to_recover(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    kill_at(monkeypatch, "resume_dry_run")
    die_in_edit(capsys, pid, work)
    assert edit_run_rows() == [] and stored(pid) == old
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == [] and stored(pid) == old


def test_a_kill_after_the_run_was_recorded_before_resume_takes_the_run_back(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    fake.script("claude-session", "resume_dry_run", {"doc": good_doc(make_launch(), run=2)})
    kill_at(monkeypatch, "resume")
    die_in_edit(capsys, pid, work)
    assert [r[0] for r in edit_run_rows()] == [2] and edit_run_rows()[0][3] == "open"
    assert columns(pid, "runs")[0] == 2
    lease_expires(clock)
    status_script(fake, pid, {"doc": {"current_run": 1}})  # claude-session never allocated run 2
    code, doc, _ = recover(capsys)
    assert code == 0 and stored(pid) == old and edit_run_rows() == []
    assert doc["recoveries"] == [
        {"attempt_id": None, "proposal_id": pid, "kind": "edit", "result": "runner_lost"}
    ]
    assert "stop" not in csteps(fake)


# --- (c): the run is live ------------------------------------------------------------------


def test_a_kill_during_the_resume_stops_the_exact_session_and_notes_runner_lost(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    fake.script("claude-session", "resume_dry_run", {"doc": good_doc(make_launch(), run=2)})
    kill_at(monkeypatch, "resume")
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    live = {"doc": {**WORKING["doc"], "current_run": 2}}
    live["doc"]["run"] = {**live["doc"]["run"], "run": 2}
    ended = {"doc": {**KILLED["doc"], "current_run": 2}}
    ended["doc"]["run"] = {**ended["doc"]["run"], "run": 2}
    prior = [live] * len([c for c in steps(fake) if c == "status"])  # the fake counts calls
    status_script(fake, pid, *prior, live, ended)
    fake.script("claude-session", "stop", {"variant": "live", "doc": {"run": 2}})
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"][0]["result"] == "runner_lost"
    (stop,) = [c for c in fake.calls("claude-session") if c["step"] == "stop"]
    assert stop["argv"] == ["stop", ID, "--grace", "5s", "--json"]
    now = stored(pid)
    assert core(now) == core(old)  # state, revision, runs, outcome, replacements unchanged
    err = json.loads(now[5])
    assert (
        err["reason"] == "runner_lost" and err["run"] == 2 and set(err) == {"reason", "run", "at"}
    )
    assert edit_run_rows()[0][3] == "killed"


# --- (d) and (e): the run finished ``done`` ---------------------------------------------------


def validated_pairs(pid: str) -> bool:
    return json.loads(stored(pid)[4]) == NEW_PAIRS


def test_a_kill_after_resume_returned_validates_and_stores_the_revision(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, path = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    assert edit_run_rows()[0][3] == "open" and stored(pid)[1] == 1
    lease_expires(clock)
    before = len(steps(fake))
    code, doc, _ = recover(capsys)
    assert code == 0
    assert doc["recoveries"] == [
        {"attempt_id": None, "proposal_id": pid, "kind": "edit", "result": "ready"}
    ]
    state, revision, runs, outcome, _, error = stored(pid)
    assert (state, revision, runs, outcome, error) == ("ready", 2, 2, "edit", None)
    assert validated_pairs(pid)
    assert columns(pid, "pre_sha256, post_sha256")[1] == sha(
        TEXT.replace("Body.", "Shorter body.").encode()
    )
    assert edit_run_rows()[0][3:5] == ("exited", "done")
    assert steps(fake)[before:] == ["status"]  # not stopped, not forgotten: ready keeps it
    assert lease_count() == 0


def test_a_kill_after_the_run_was_closed_before_the_store_is_still_recovered(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    real = artifact.judge
    monkeypatch.setattr(artifact, "judge", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    die_in_edit(capsys, pid, work)
    assert edit_run_rows()[0][3:5] == ("exited", "done")  # the live path closed it already
    assert stored(pid)[1] == 1 and stored(pid)[5] is None  # and stored nothing
    monkeypatch.setattr(artifact, "judge", real)
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"][0]["result"] == "ready"
    assert stored(pid)[1] == 2 and validated_pairs(pid) and stored(pid)[5] is None


def test_recovery_of_a_finished_edit_is_idempotent(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    recover(capsys)
    first = (stored(pid), columns(pid, "updated_at, plan_sha256"), edit_run_rows())
    calls = len(only(fake, "resume_dry_run", "resume"))
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == []
    assert (stored(pid), columns(pid, "updated_at, plan_sha256"), edit_run_rows()) == first
    assert len(only(fake, "resume_dry_run", "resume")) == calls  # nothing is asked again


def test_a_recovered_revision_that_fails_validation_notes_its_reason(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    writes_revision(fake, spy, frozen, marker="not the marker")
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"][0]["kind"] == "edit"
    now = stored(pid)
    assert core(now) == core(old)
    err = json.loads(now[5])
    assert err["reason"] == "marker_mismatch" and err["run"] == 2
    assert edit_run_rows()[0][3] == "exited" and lease_count() == 0


def test_a_replayed_run_one_artifact_is_an_identity_mismatch_in_recovery(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    writes_revision(fake, spy, frozen, run_token="x" * 24)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    recover(capsys)
    now = stored(pid)
    assert core(now) == core(old) and json.loads(now[5])["reason"] == "identity_mismatch"


def test_a_target_that_changed_since_the_run_staged_is_stale_in_recovery(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, path = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    path.write_text(TEXT + "\nchanged while the process was dead\n")
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"][0] == {
        "attempt_id": None, "proposal_id": pid, "kind": "edit", "result": "stale",
    }  # fmt: skip
    assert columns(pid, "state, reason, last_revision_error") == ("stale", None, None)
    assert "forget" in steps(fake)  # a stale proposal keeps no session
    assert edit_run_rows()[0][3] == "exited"


def test_a_gone_target_is_stale_in_recovery(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, path = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    path.unlink()
    lease_expires(clock)
    recover(capsys)
    assert columns(pid, "state")[0] == "stale"


def test_a_session_that_is_not_ours_is_never_validated_stopped_or_forgotten(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    writes_revision(fake, spy, frozen, labels=["owner=someone-else", f"proposal={pid}"])
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    before = len(steps(fake))
    recover(capsys)
    assert steps(fake)[before:] == ["status"]
    now = stored(pid)
    assert core(now) == core(old) and json.loads(now[5])["reason"] == "runner_lost"


def test_a_row_that_moved_on_is_only_closed_never_validated(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    with store.open_store() as db, db.write() as tx:
        tx.execute("UPDATE proposals SET state = 'failed', reason = 'write_failed'")
    lease_expires(clock)
    recover(capsys)
    state, revision, _, _, _, error = stored(pid)
    assert (state, revision, error) == ("failed", 1, None)
    assert edit_run_rows()[0][3] == "exited"


def test_a_lease_taken_over_during_the_recovery_writes_nothing(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    real = gateway.run

    def taken(argv: list[str], **kw: Any) -> gateway.CallResult:
        got = real(argv, **kw)
        if Spy.step(argv) == "status":
            with store.open_store() as db, db.write() as tx:
                tx.execute("UPDATE leases SET token = 'someone-else' WHERE object_id = ?", (pid,))
        return got

    monkeypatch.setattr(gateway, "run", taken)
    recover(capsys)
    assert core(stored(pid)) == core(old)
    assert edit_run_rows()[0][3] == "open"  # the new holder settles it


def test_recovery_never_calls_a_hook_or_the_attention_command(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fake_shell: Path,
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    marker = work / "hook-ran"
    write_config(
        Path(os.environ["HOME"]),
        f'hooks:\n  post-attention:\n    - cmd: "touch {marker}"\n'
        f'  pre-draft:\n    - cmd: "touch {marker}"\n',
    )
    lease_expires(clock)
    recover(capsys)
    assert not marker.exists() and columns(pid, "revision")[0] == 2


def test_the_recovered_revision_is_logged_as_a_state_entry(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)

    def records() -> list[dict[str, Any]]:
        lines = (gateway.state_dir() / "log.jsonl").read_text().splitlines()
        return [r for r in map(json.loads, lines) if r["action"] == "proposal_state"]

    before = len(records())
    lease_expires(clock)
    recover(capsys)
    got = records()
    assert len(got) == before + 1
    assert (got[-1]["proposal_id"], got[-1]["state"], got[-1]["revision"]) == (pid, "ready", 2)


# --- failures clear on any state change away from ready or no_change -------------------------


def test_last_revision_error_is_cleared_when_the_proposal_is_rejected(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen, marker="not the marker")
    assert edit_cli(capsys, pid, instruction(work))[0] == 12
    assert revision_error(pid) is not None
    capsys.readouterr()
    assert main(["reject", pid, "--json"]) == 0
    assert columns(pid, "state, last_revision_error") == ("rejected", None)


# --- the revision cap -----------------------------------------------------------------------


def run_edits(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str],
    pid: str, count: int, **change: Any,
) -> list[int]:  # fmt: skip
    codes = []
    for run in range(2, 2 + count):
        writes_revision(fake, spy, frozen, run=run, **change)
        codes.append(edit_cli(capsys, pid, instruction(work))[0])
    return codes


def test_run_limits_revisions_succeeds_and_the_next_is_revision_limit(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(Path(os.environ["HOME"]), "limits:\n  revisions: 3\n")
    pid, _ = ready(fake, spy, work, frozen, capsys)
    assert run_edits(fake, spy, work, frozen, capsys, pid, 3) == [0, 0, 0]
    assert columns(pid, "revision, runs") == (4, 4)
    calls = len(only(fake, "resume_dry_run", "resume"))
    code, doc, _ = edit_cli(capsys, pid, instruction(work))
    assert code == 20 and doc["error"]["details"]["reason"] == "revision_limit"
    assert (
        len(only(fake, "resume_dry_run", "resume")) == calls and lease_count() == 0 and slots() == 4
    )


def test_failed_runs_count_against_the_cap(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(Path(os.environ["HOME"]), "limits:\n  revisions: 2\n")
    pid, _ = ready(fake, spy, work, frozen, capsys)
    assert run_edits(fake, spy, work, frozen, capsys, pid, 2, marker="not the marker") == [12, 12]
    assert columns(pid, "revision, runs, state") == (1, 3, "ready")
    code, doc, _ = edit_cli(capsys, pid, instruction(work))
    assert code == 20 and doc["error"]["details"]["reason"] == "revision_limit"
    err = revision_error(pid)
    assert err is not None and err["run"] == 3  # the last failure stays visible


def test_a_run_claude_session_refused_before_allocating_does_not_count(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(Path(os.environ["HOME"]), "limits:\n  revisions: 1\n")
    pid, _ = ready(fake, spy, work, frozen, capsys)
    fake.script("claude-session", "resume_dry_run", {"doc": good_doc(make_launch(), run=2)})
    fake.outcome("resume", "launch_failed")  # refused before a run was allocated
    code, _, _ = edit_cli(capsys, pid, instruction(work))
    assert code != 0 and columns(pid, "runs")[0] == 1 and edit_run_rows() == []
    writes_revision(fake, spy, frozen)
    assert edit_cli(capsys, pid, instruction(work))[0] == 0  # the one allowed run is still there


def test_a_recovered_run_counts_against_the_cap(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    write_config(Path(os.environ["HOME"]), "limits:\n  revisions: 1\n")
    pid, _ = ready(fake, spy, work, frozen, capsys)
    fake.script("claude-session", "resume_dry_run", {"doc": good_doc(make_launch(), run=2)})
    kill_at(monkeypatch, "resume")
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    live = {"doc": {**WORKING["doc"], "current_run": 2}}
    live["doc"]["run"] = {**live["doc"]["run"], "run": 2}
    ended = {"doc": {**KILLED["doc"], "current_run": 2}}
    ended["doc"]["run"] = {**ended["doc"]["run"], "run": 2}
    prior = [live] * len([c for c in steps(fake) if c == "status"])  # the fake counts calls
    status_script(fake, pid, *prior, live, ended)
    fake.script("claude-session", "stop", {"variant": "live", "doc": {"run": 2}})
    code, doc, _ = edit_cli(capsys, pid, instruction(work))
    assert code == 20 and doc["error"]["details"]["reason"] == "revision_limit"
    assert columns(pid, "runs")[0] == 2


# --- review round 1: corrupt columns, ownership of a stop, no second recovery, gaps ---------------


def die_after_close(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pid: str, work: Path
) -> None:
    """The process dies after the run was closed ``done`` and before the revision was stored."""
    real = artifact.judge
    monkeypatch.setattr(artifact, "judge", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    die_in_edit(capsys, pid, work)
    monkeypatch.setattr(artifact, "judge", real)
    assert edit_run_rows()[0][3:5] == ("exited", "done") and stored(pid)[1] == 1


def set_column(pid: str, column: str, value: str | None) -> None:
    with store.open_store() as db, db.write() as tx:
        tx.execute(f"UPDATE proposals SET {column} = ? WHERE id = ?", (value, pid))


def candidates() -> list[tuple[str, str]]:
    from self_improve import recovery

    with store.open_store() as db:
        return recovery._candidates(db)


@pytest.mark.parametrize(
    "bad",
    ["{bad", "[" * 1001 + "]" * 1001, "5", "[1]", '"text"', '{"reason": "x"}'],
    ids=["syntax", "deep", "5", "list", "str", "no-run"],
)
def test_a_corrupt_last_revision_error_never_aborts_the_pass(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bad: str,
) -> None:  # fmt: skip
    """A damaged error column is "no failure for this run": the closed run is recovered once, the
    column is rewritten (cleared by the stored revision) and the next pass finds nothing."""
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    die_after_close(monkeypatch, capsys, pid, work)
    set_column(pid, "last_revision_error", bad)
    lease_expires(clock)
    assert [p for p, _ in candidates()] == [pid]  # no OperationalError from the SQL
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["ready"]
    assert stored(pid)[1] == 2 and stored(pid)[5] is None
    assert candidates() == []
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == []


def test_a_corrupt_error_column_does_not_hide_the_other_candidates(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    from .test_recovery import ready_with_open_edit

    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    die_after_close(monkeypatch, capsys, pid, work)
    set_column(pid, "last_revision_error", "{bad")
    with store.open_store() as db:
        ready_with_open_edit(db, "sp-bbbbbbbb")
    assert sorted(p for p, _ in candidates()) == sorted([pid, "sp-bbbbbbbb"])


def test_a_corrupt_context_warnings_column_does_not_abort_the_recovery(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    set_column(pid, "context_warnings", "{bad")
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["ready"]
    assert stored(pid)[1] == 2 and columns(pid, "context_warnings")[0] != "{bad"


def stop_reporting(fake: FakeScript, run: int, variant: str = "live") -> None:
    fake.script("claude-session", "stop", {"variant": variant, "doc": {"run": run}})


def test_stop_session_succeeds_only_for_the_run_it_was_asked_about(
    fake: FakeScript, isolated_environment: Path
) -> None:
    stop_reporting(fake, 3)
    assert session.stop_session(ID) is True  # no run asked: any final run
    assert session.stop_session(ID, None, 3) is True
    assert session.stop_session(ID, None, 2) is False  # it ended another run: not ours


def test_a_stop_that_ended_another_run_leaves_the_row_pending(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    fake.script("claude-session", "resume_dry_run", {"doc": good_doc(make_launch(), run=2)})
    kill_at(monkeypatch, "resume")
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    live = {"doc": {**WORKING["doc"], "current_run": 2}}
    live["doc"]["run"] = {**live["doc"]["run"], "run": 2}
    prior = [live] * len([c for c in steps(fake) if c == "status"])
    status_script(fake, pid, *prior, live, live)  # still live after the stop
    stop_reporting(fake, 3)  # the stop says it ended run 3, not ours
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == [] and core(stored(pid)) == core(old)
    assert stored(pid)[5] is None and edit_run_rows()[0][3] == "open" and lease_count() == 0


def test_a_live_run_that_already_filed_done_is_stopped_then_validated_and_stored(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    done = fake._steps["claude-session:status"]  # scripted by the resume that just ran
    lease_expires(clock)
    live = {"doc": {**WORKING["doc"], "current_run": 2}}
    live["doc"]["run"] = {**live["doc"]["run"], "run": 2, **done["doc"]["run"]}
    live["doc"]["run"].update(state="working", outcome=None, end_reason=None, exit_code=None)
    prior = [done] * len([c for c in steps(fake) if c == "status"])
    status_script(fake, pid, *prior, live, done)
    stop_reporting(fake, 2, "live_reported")
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["ready"]
    assert "stop" in steps(fake) and stored(pid)[1] == 2 and validated_pairs(pid)
    assert edit_run_rows()[0][3:5] == ("exited", "done")


@pytest.mark.parametrize("path", ["open", "closed"])
def test_a_failed_validation_is_never_recovered_a_second_time(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], path: str,
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen, marker="not the marker")
    if path == "open":
        kill_at(monkeypatch, "resume", after=True)
        die_in_edit(capsys, pid, work)
    else:
        real = artifact.judge
        monkeypatch.setattr(artifact, "judge", lambda *a, **k: (_ for _ in ()).throw(Crash()))
        die_in_edit(capsys, pid, work)
        monkeypatch.setattr(artifact, "judge", real)
    lease_expires(clock)
    _, doc, _ = recover(capsys)
    assert [r["result"] for r in doc["recoveries"]] == ["failed"]
    first = (stored(pid), edit_run_rows())
    assert first[0][5] is not None and json.loads(first[0][5])["reason"] == "marker_mismatch"
    calls = len(steps(fake))
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == []
    assert len(steps(fake)) == calls  # no new status call
    assert (stored(pid), edit_run_rows()) == first  # `at` unchanged
    assert candidates() == []  # and the row is no longer a candidate


def test_a_hook_configuration_that_recovery_ignores_fires_on_a_live_propose(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    capsys: pytest.CaptureFixture[str],
    fake_shell: Path,
) -> None:
    """Positive control of ``test_recovery_never_calls_a_hook_or_the_attention_command``: the same
    configuration, on a path that does fire (``post-attention`` is only a hook-point until #40, so
    ``pre-draft`` stands in), touches its own marker."""
    ran = work / "pre-draft-ran"
    write_config(
        Path(os.environ["HOME"]),
        f'hooks:\n  post-attention:\n    - cmd: "touch {work / "hook-ran"}"\n'
        f'  pre-draft:\n    - cmd: "touch {ran}"\n',
    )
    ready(fake, spy, work, frozen, capsys)
    assert ran.exists() and not (work / "hook-ran").exists()


def test_a_row_recorded_before_migration_five_is_runner_lost(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    old = stored(pid)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    with store.open_store() as db, db.write() as tx:
        tx.execute("UPDATE runs SET run_token = NULL, target_sha256 = NULL WHERE kind = 'edit'")
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["runner_lost"]
    now = stored(pid)
    assert core(now) == core(old) and json.loads(now[5])["reason"] == "runner_lost"


def test_a_recovered_revision_to_no_change_is_stored_and_logged_as_such(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen, outcome="no_change", replacements=[], rationale="Fine.")
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["no_change"]
    assert columns(pid, "state, revision, post_sha256") == ("no_change", 2, None)
    lines = (gateway.state_dir() / "log.jsonl").read_text().splitlines()
    last = [r for r in map(json.loads, lines) if r["action"] == "proposal_state"][-1]
    assert (last["state"], last["revision"]) == ("no_change", 2)


def test_a_recovered_revision_stored_under_a_required_sandbox(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    write_config(Path(os.environ["HOME"]), "draft:\n  sandbox: required\n")
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["ready"]
    assert stored(pid)[1] == 2


def test_a_closed_unstored_run_with_an_unknown_status_is_pending_and_writes_nothing(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    die_after_close(monkeypatch, capsys, pid, work)
    before = (stored(pid), edit_run_rows(), columns(pid, "updated_at"))
    fake.script("claude-session", "status", {"exit": 1})
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and doc["recoveries"] == []
    assert (stored(pid), edit_run_rows(), columns(pid, "updated_at")) == before
    assert lease_count() == 0 and len(candidates()) == 1  # still there for the next command


def test_a_no_change_proposal_revised_and_killed_is_recovered_to_ready(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    writes_artifact(fake, spy, frozen, outcome="no_change", replacements=[], rationale="Fine.")
    _, doc, _ = run_propose(capsys, work)
    pid = doc["proposals"][0]["id"]
    assert stored(pid)[0] == "no_change"
    writes_revision(fake, spy, frozen, replacements=[{"old": "Body.", "new": "Fuller body."}])
    kill_at(monkeypatch, "resume", after=True)
    die_in_edit(capsys, pid, work)
    lease_expires(clock)
    code, doc, _ = recover(capsys)
    assert code == 0 and [r["result"] for r in doc["recoveries"]] == ["ready"]
    assert stored(pid)[:2] == ("ready", 2)


def test_a_closed_run_without_a_frozen_artifact_is_not_a_candidate(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    die_after_close(monkeypatch, capsys, pid, work)
    assert [p for p, _ in candidates()] == [pid]
    with store.open_store() as db, db.write() as tx:
        tx.execute("UPDATE runs SET artifact_sha256 = NULL WHERE kind = 'edit'")
    assert candidates() == []


def test_unstored_is_true_only_for_a_closed_run_above_the_revision_without_its_own_failure(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, clock: Clock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    from self_improve import recovery

    pid, _ = ready(fake, spy, work, frozen, capsys)
    writes_revision(fake, spy, frozen)
    die_after_close(monkeypatch, capsys, pid, work)

    def unstored() -> bool:
        with store.open_store() as db:
            p = proposals.get(db.conn, pid)
            row = recovery._run_row(db.conn, pid, "edit", unsettled=True)
        assert p is not None and row is not None and row.closed
        return recovery._unstored(p, row)

    assert unstored() is True
    set_column(pid, "last_revision_error", json.dumps({"reason": "x", "run": 2, "at": "t"}))
    assert unstored() is False  # a failure for this very run: not again
    set_column(pid, "last_revision_error", json.dumps({"reason": "x", "run": 1, "at": "t"}))
    assert unstored() is True  # a failure of another run does not count
    set_column(pid, "last_revision_error", None)
    set_column(pid, "revision", "2")
    assert unstored() is False  # the revision of the run was stored
