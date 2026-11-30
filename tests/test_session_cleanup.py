# ruff: noqa: F811
"""Forgetting draft sessions (issue #28): ``forget_session``, ``reject``, ``accept`` step 15 and
the ``prune`` sweep, against the fake claude-session (no real binary is ever run)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from self_improve import csdocs, gateway, leases, session, sessioncleanup, store
from self_improve.errors import CliError

from . import schemacheck
from .fakemod import fake as fakedocs
from .fakes import FakeScript
from .test_proposals import Clock, clock, state_of  # noqa: F401
from .test_reject_prune import (  # noqa: F401  (fixtures)
    add_applies,
    cli,
    db,
    exists,
    log_lines,
    old,
    raw,
)
from .test_session import Spy, spy  # noqa: F401

ID = fakedocs.SESSION
PID = "sp-aaaaaaaa"


def own_labels(pid: str = PID) -> dict[str, Any]:
    labels = ["kind=improve", "owner=self-improve", f"proposal={pid}", "retro=ra-abcdefgh"]
    return {"doc": {"labels": sorted(labels)}}


def with_session(db: store.Store, pid: str, state: str, sid: str = ID, **kw: Any) -> None:
    raw(db, pid, state, **kw)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET csession_id = ? WHERE id = ?", (sid, pid))


def steps(fake: FakeScript) -> list[str]:
    return [c["step"] for c in fake.calls("claude-session")]


def cleanup_rows(db: store.Store) -> list[tuple[Any, ...]]:
    return [
        tuple(r)
        for r in db.conn.execute(
            "SELECT proposal_id, csession_id, result FROM session_cleanup ORDER BY proposal_id"
        )
    ]


@pytest.fixture
def cs(fake_script: FakeScript) -> FakeScript:
    """The fakes with a status that carries this tool's labels for ``PID``."""
    fake_script.script("claude-session", "status", own_labels())
    return fake_script


# --- the forget call --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ({}, "purged"),
        ({"exit": 12}, "unpurged"),  # purged: false, the session stays forgotten
        ({"exit": 10}, "gone"),  # a retry after purged: false
        ({"exit": 20}, "live"),
        ({"exit": 1}, "failed"),
        ({"exit": 2}, "failed"),
        ({"exit": 21}, "failed"),
        ({"raw": "garbage", "exit": 0}, "failed"),
        ({"raw": "", "exit": 12}, "failed"),
        ({"doc": {"forgotten": [{"purged": False}]}}, "failed"),  # exit 0 with purged false
        ({"doc": {"forgotten": [{"csession_id": "cs-bcdefghi"}]}}, "failed"),  # another session
        ({"exit": 0, "raw": '{"dry_run": false, "forgotten": [], "skipped": []}'}, "failed"),
    ],
)
def test_forget_session_maps_every_answer(
    fake_script: FakeScript, script: dict[str, Any], expected: str
) -> None:
    if script:
        fake_script.script("claude-session", "forget", script)
    assert session.forget_session(ID) == expected
    assert session.cleanup_session(ID) is (expected in ("purged", "unpurged", "gone"))


def test_forget_session_validates_the_id_and_asks_for_purge(
    fake_script: FakeScript, fakebin: Path
) -> None:
    with pytest.raises(ValueError):
        session.forget_session("--purge")
    session.forget_session(ID)
    (call,) = fake_script.calls("claude-session")
    assert call["argv"] == ["forget", ID, "--purge", "--json"]


# --- prune ------------------------------------------------------------------------------------


def test_prune_forgets_the_session_of_a_closed_proposal_once(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0, doc
    schemacheck.assert_valid(doc, "cli/prune.json")
    assert doc["removed"]["sessions"] == 1 and doc["warnings"] == []
    assert steps(cs) == ["status", "forget"]
    assert cleanup_rows(db) == [(PID, ID, "purged")]
    code, doc, _ = cli(capsys, "prune")  # done: never repeated
    assert doc["removed"]["sessions"] == 0 and steps(cs) == ["status", "forget"]


@pytest.mark.parametrize("state", ["refused", "rejected", "failed", "stale", "undone", "applied"])
def test_every_closed_state_loses_its_session(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    with_session(db, PID, state, finished=old(1), applied_at=old(1))
    assert cli(capsys, "prune")[1]["removed"]["sessions"] == 1


@pytest.mark.parametrize("state", ["ready", "no_change", "unresolved", "drafting"])
def test_open_states_keep_their_session(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    with_session(db, PID, state, updated=old(0))
    leases.acquire(db, PID)  # a live drafting row is not recovered either
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["sessions"] == 0
    assert "forget" not in steps(cs) and cleanup_rows(db) == []


def test_a_live_lease_or_an_applies_row_skips_the_proposal(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "stale", finished=old(1))
    with_session(db, "sp-bbbbbbbb", "stale", finished=old(1))
    leases.acquire(db, PID)
    add_applies(db, "sp-bbbbbbbb")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["sessions"] == 0 and steps(cs) == []


def test_a_failed_forget_is_cleanup_incomplete_and_retried(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "forget", {"exit": 1})
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["warnings"] == ["cleanup_incomplete"]
    assert doc["removed"]["sessions"] == 0 and cleanup_rows(db) == []
    cs.script("claude-session", "forget", {})
    code, doc, _ = cli(capsys, "prune")
    assert doc["warnings"] == [] and doc["removed"]["sessions"] == 1
    assert cleanup_rows(db) == [(PID, ID, "purged")]


def test_purged_false_is_done_and_never_retried(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "forget", {"exit": 12})
    code, doc, err = cli(capsys, "prune")
    assert code == 0 and doc["warnings"] == [] and doc["removed"]["sessions"] == 1
    assert cleanup_rows(db) == [(PID, ID, "unpurged")] and "claude-session removes" in err
    cli(capsys, "prune")
    assert steps(cs).count("forget") == 1  # no loop on purged: false


def test_exit_10_is_an_already_forgotten_session(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "forget", {"exit": 10})
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["warnings"] == [] and doc["removed"]["sessions"] == 0
    assert cleanup_rows(db) == [(PID, ID, "gone")]


def test_a_session_claude_session_no_longer_knows_is_gone_without_a_forget(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "status", {"exit": 10})
    assert cli(capsys, "prune")[1]["warnings"] == []
    assert steps(cs) == ["status"] and cleanup_rows(db) == [(PID, ID, "gone")]


def test_an_unreadable_status_is_cleanup_incomplete_and_forgets_nothing(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "status", {"exit": 1})
    code, doc, _ = cli(capsys, "prune")
    assert doc["warnings"] == ["cleanup_incomplete"] and "forget" not in steps(cs)
    assert cleanup_rows(db) == []


@pytest.mark.parametrize(
    "labels",
    [[], ["owner=self-improve"], [f"proposal={PID}"], ["owner=other", f"proposal={PID}"],
     ["owner=self-improve", "proposal=sp-bbbbbbbb"],
     ["owner=self-improve", "owner=other", f"proposal={PID}"],
     ["owner=self-improve", f"proposal={PID}", "proposal=sp-bbbbbbbb"]],
)  # fmt: skip
def test_a_label_mismatch_refuses_to_touch_the_session(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str], labels: list[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "status", {"doc": {"labels": labels}})
    code, doc, err = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["sessions"] == 0
    assert "forget" not in steps(cs) and "stop" not in steps(cs)
    assert cleanup_rows(db) == [(PID, ID, "refused")] and "not its own" in err
    cli(capsys, "prune")
    assert steps(cs).count("status") == 1  # never retried


def test_a_status_for_another_session_id_is_a_mismatch(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1), sid="cs-bcdefghi")  # the fake answers ID
    cli(capsys, "prune")
    assert "forget" not in steps(cs) and cleanup_rows(db)[0][2] == "refused"


def test_prune_forgets_the_sessions_of_rows_it_expires(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "ready", created=old(61), updated=old(61))
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and state_of(db, PID) == "rejected"
    assert doc["removed"]["sessions"] == 1 and steps(cs) == ["status", "forget"]


def test_session_artifacts_count_frozen_copies_of_purged_sessions(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    with db.write() as tx:
        for run, sha in ((1, "a" * 64), (2, None), (3, "b" * 64)):
            tx.execute(
                "INSERT INTO runs (proposal_id, run_number, kind, state, artifact_sha256)"
                " VALUES (?, ?, 'edit', 'exited', ?)",
                (PID, run, sha),
            )
    assert cli(capsys, "prune")[1]["removed"]["session_artifacts"] == 2


def test_dry_run_counts_and_calls_nothing(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    code, doc, _ = cli(capsys, "prune", "--dry-run")
    assert code == 0 and doc["removed"]["sessions"] == 1 and steps(cs) == []
    assert cleanup_rows(db) == []


def test_the_prune_lease_is_renewed_before_each_session(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    for pid in ("sp-aaaaaaaa", "sp-bbbbbbbb", "sp-cccccccc"):
        with_session(db, pid, "failed", finished=old(1))
    seen: list[str] = []
    real = leases.renew
    monkeypatch.setattr(
        leases, "renew", lambda d, lease: (seen.append(lease.object_id), real(d, lease))[1]
    )
    cs.script("claude-session", "status", {"exit": 10})  # three cheap sessions
    cli(capsys, "prune")
    assert seen.count("prune") >= 3 + 3  # the phases, and one per session


def test_a_lost_prune_lease_stops_the_sweep(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    with_session(db, PID, "failed", finished=old(1))
    out = sessioncleanup.sweep_sessions(db, lambda: False)
    assert out.stopped and out.sessions == 0 and steps(cs) == []


# --- reject -----------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["ready", "no_change", "failed", "stale"])
def test_reject_forgets_the_draft_session(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    with_session(db, PID, state, target="/t/x")
    code, doc, _ = cli(capsys, "reject", PID)
    assert code == 0 and doc["state"] == "rejected"
    assert steps(cs) == ["status", "forget"] and cleanup_rows(db) == [(PID, ID, "purged")]


def test_reject_without_a_session_calls_nothing(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "unresolved")
    assert cli(capsys, "reject", PID)[0] == 0 and steps(cs) == []


def test_a_failing_forget_never_blocks_reject_and_prune_retries(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "ready", target="/t/x")
    cs.script("claude-session", "forget", {"exit": 1})
    code, doc, _ = cli(capsys, "reject", PID)
    assert code == 0 and state_of(db, PID) == "rejected" and cleanup_rows(db) == []
    cs.script("claude-session", "forget", {})
    code, doc, _ = cli(capsys, "prune")
    assert doc["removed"]["sessions"] == 1 and cleanup_rows(db) == [(PID, ID, "purged")]


def test_reject_with_a_foreign_session_touches_nothing(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "ready", target="/t/x")
    cs.script("claude-session", "status", {"doc": {"labels": ["owner=someone-else"]}})
    assert cli(capsys, "reject", PID)[0] == 0
    assert "forget" not in steps(cs) and cleanup_rows(db)[0][2] == "refused"


def test_reject_dry_run_calls_nothing(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "ready", target="/t/x")
    assert cli(capsys, "reject", PID, "--dry-run")[0] == 0 and steps(cs) == []


# --- leftover per-run files -------------------------------------------------------------------


def stage_files(pid: str, run: int, *, prompt: bool = True) -> list[Path]:
    root = gateway.state_dir()
    made = []
    inputs = root / "inputs" / pid / str(run)
    inputs.mkdir(parents=True, mode=0o700)
    for part in (root / "inputs", root / "inputs" / pid, inputs):
        part.chmod(0o700)
    for name in ("request.json", "target.md"):
        (inputs / name).write_text("{}")
        made.append(inputs / name)
    if prompt:
        directory = root / "prompts" / pid
        directory.mkdir(parents=True, mode=0o700)
        for part in (root / "prompts", directory):
            part.chmod(0o700)
        (directory / f"run-{run}.md").write_text("p")
        made.append(directory / f"run-{run}.md")
    return made


def open_run(db: store.Store, pid: str, run: int, state: str) -> None:
    with db.write() as tx:
        tx.execute(
            "INSERT INTO runs (proposal_id, run_number, kind, state) VALUES (?, ?, 'draft', ?)",
            (pid, run, state),
        )


def test_leftover_files_of_a_finished_run_are_removed(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "failed", finished=old(1))
    open_run(db, PID, 1, "exited")
    files = stage_files(PID, 1)
    outcome = gateway.state_dir() / "outcomes"
    (outcome / f"{PID}.json").write_text("{}")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["temp_files"] == 4
    assert not any(f.exists() for f in files) and not (outcome / f"{PID}.json").exists()
    assert not (gateway.state_dir() / "inputs" / PID).exists()


def test_files_of_an_open_run_a_drafting_row_or_a_live_lease_stay(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "failed", finished=old(1))
    open_run(db, PID, 1, "open")
    raw(db, "sp-bbbbbbbb", "drafting")
    leases.acquire(db, "sp-bbbbbbbb")
    raw(db, "sp-cccccccc", "stale", finished=old(1))
    leases.acquire(db, "sp-cccccccc")
    kept = stage_files(PID, 1)
    kept += stage_files("sp-bbbbbbbb", 1)
    kept += stage_files("sp-cccccccc", 1)
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["temp_files"] == 0
    assert all(f.exists() for f in kept)


def test_a_finished_run_goes_while_the_open_run_of_the_same_proposal_stays(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "failed", finished=old(1))
    open_run(db, PID, 1, "exited")
    open_run(db, PID, 2, "open")
    gone = stage_files(PID, 1)
    root = gateway.state_dir() / "inputs" / PID / "2"
    root.mkdir(mode=0o700)
    (root / "request.json").write_text("{}")
    cli(capsys, "prune")
    assert not any(f.exists() for f in gone) and (root / "request.json").exists()


def test_an_unfamiliar_entry_is_left_and_reported_incomplete(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "failed", finished=old(1))
    open_run(db, PID, 1, "exited")
    files = stage_files(PID, 1, prompt=False)
    (files[0].parent / "sub").mkdir()
    (files[0].parent / "link").symlink_to("/etc/hostname")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and "cleanup_incomplete" in doc["warnings"]
    assert not files[0].exists() and (files[0].parent / "sub").is_dir()
    assert os.path.islink(files[0].parent / "link")


def test_names_that_are_not_proposal_ids_are_never_touched(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    stage_files("not-a-proposal", 1)
    stray = gateway.state_dir() / "inputs" / "stray.txt"
    stray.write_text("x")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["temp_files"] == 0 and stray.exists()


# --- the label rule ---------------------------------------------------------------------------


def status_with(labels: list[str], sid: str = ID) -> csdocs.Status:
    doc = fakedocs.status(1)
    doc.update(labels=labels, csession_id=sid)
    return csdocs.parse_status(json.dumps(doc))


@pytest.mark.parametrize(
    ("labels", "ok"),
    [
        (["kind=improve", "owner=self-improve", f"proposal={PID}"], True),
        (
            ["candidate=c1", "kind=improve", "owner=self-improve", f"proposal={PID}", "retro=r"],
            True,
        ),
        (["owner=self-improve", f"proposal={PID}", "retro=a", "retro=b"], True),  # other keys: any
        ([f"proposal={PID}"], False),  # no owner label
        (["owner=self-improve"], False),  # no proposal label
        (["kind=improve", "owner=self-improve"], False),
        (["owner=other", f"proposal={PID}"], False),
        (["owner=self-improve", "owner=other", f"proposal={PID}"], False),  # two owners
        (["owner=self-improve", "owner=self-improve", f"proposal={PID}"], False),
        (["owner=self-improve", f"proposal={PID}", "proposal=sp-bbbbbbbb"], False),  # two proposals
        (["owner=self-improve", "proposal=sp-bbbbbbbb"], False),
    ],
)
def test_label_ok_needs_exactly_one_owner_and_one_proposal_label(
    labels: list[str], ok: bool
) -> None:
    assert sessioncleanup.label_ok(status_with(labels), PID, ID) is ok


def test_label_ok_needs_the_same_session_id() -> None:
    labels = ["owner=self-improve", f"proposal={PID}"]
    assert sessioncleanup.label_ok(status_with(labels, "cs-bcdefghi"), PID, ID) is False


# --- a schema-invalid status is "unknown", retried --------------------------------------------


def test_a_schema_invalid_status_is_retried_never_recorded_refused(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    cs.script("claude-session", "status", {"doc": {"state": "no-such-state"}})  # exit 0
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["warnings"] == ["cleanup_incomplete"]
    assert "forget" not in steps(cs) and cleanup_rows(db) == []
    cs.script("claude-session", "status", own_labels())  # a later valid answer
    code, doc, _ = cli(capsys, "prune")
    assert doc["warnings"] == [] and doc["removed"]["sessions"] == 1
    assert cleanup_rows(db) == [(PID, ID, "purged")]


def test_ownership_maps_an_invalid_status_to_unknown(cs: FakeScript) -> None:
    cs.script("claude-session", "status", {"doc": {"state": "no-such-state"}})
    assert sessioncleanup.read_status(ID) == "invalid"
    assert sessioncleanup.ownership(PID, ID) == "unknown"


def test_a_schema_invalid_status_after_reject_is_retried_by_prune(
    db: store.Store, cs: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    with_session(db, PID, "ready", target="/t/x")
    cs.script("claude-session", "status", {"doc": {"state": "no-such-state"}})
    assert cli(capsys, "reject", PID)[0] == 0
    assert "forget" not in steps(cs) and cleanup_rows(db) == []
    cs.script("claude-session", "status", own_labels())
    code, doc, _ = cli(capsys, "prune")
    assert doc["removed"]["sessions"] == 1 and cleanup_rows(db) == [(PID, ID, "purged")]


# --- a stored id that is not a session id is never passed on ----------------------------------


def test_a_stored_id_that_is_not_a_session_id_is_never_passed_to_claude_session(
    db: store.Store, cs: FakeScript
) -> None:
    assert sessioncleanup.read_status("--purge") == "unknown"
    assert sessioncleanup.ownership(PID, "--json") == "unknown"
    raw(db, PID, "rejected", finished=old(1))
    assert sessioncleanup.forget_stored(db, PID, "--purge").result is None
    assert sessioncleanup.forget_stored(db, PID, "--purge", verify=False).result is None
    proposal = proposals_get(db, PID)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET csession_id = '--purge' WHERE id = ?", (PID,))
    sessioncleanup.forget_after_state_entry(db, proposals_get(db, PID))
    assert proposal is not None and steps(cs) == [] and cleanup_rows(db) == []


def proposals_get(db: store.Store, pid: str) -> Any:
    from self_improve import proposals

    with db.read() as conn:
        return proposals.get(conn, pid)


# --- the sweep: a live lease, the lease renewal --------------------------------------------------


def test_a_lease_taken_after_the_list_was_read_puts_the_proposal_on_the_pending_list(
    db: store.Store, cs: FakeScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    monkeypatch.setattr(sessioncleanup, "candidates", lambda *a: [(PID, ID)])
    leases.acquire(db, PID)  # an edit or a draft took it after the list was read
    out = sessioncleanup.sweep_sessions(db, lambda: True)
    assert out.pending == {PID} and steps(cs) == [] and not out.stopped


def test_the_prune_lease_is_renewed_between_the_steps_of_one_session(
    db: store.Store, cs: FakeScript
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    renewed: list[int] = []
    out = sessioncleanup.sweep_sessions(db, lambda: (renewed.append(1), True)[1])
    assert out.sessions == 1 and steps(cs) == ["status", "forget"]
    assert len(renewed) >= 3  # before the row, before the status, before the forget


def test_a_prune_lease_lost_between_the_steps_stops_before_the_next_call(
    db: store.Store, cs: FakeScript
) -> None:
    with_session(db, PID, "failed", finished=old(1))
    answers = iter([True, True, False])  # the row, the status, then the forget is refused
    out = sessioncleanup.sweep_sessions(db, lambda: next(answers))
    assert out.stopped and steps(cs) == ["status"] and cleanup_rows(db) == []


# --- leftover files: grammar, the lease, an unlink error ----------------------------------------


def test_the_sweep_holds_the_proposals_lease_while_it_decides_and_removes(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw(db, PID, "ready")
    open_run(db, PID, 1, "exited")
    old_files = stage_files(PID, 1)
    real = sessioncleanup._idle_runs
    held: list[bool] = []
    refused: list[str] = []

    def racing(conn: Any, pid: str) -> Any:
        got = real(conn, pid)
        if pid == PID:
            held.append(leases.is_live(db, PID))
            try:  # an edit or propose would take the lease here: it is not free
                leases.acquire(db, PID)
            except CliError as exc:
                refused.append(exc.details["reason"])
        return got

    monkeypatch.setattr(sessioncleanup, "_idle_runs", racing)
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and held and all(held) and set(refused) == {"already_running"}
    assert not any(f.exists() for f in old_files)
    assert not leases.is_live(db, PID)  # released afterwards


def test_files_of_a_run_staged_while_the_lease_is_held_by_another_stay(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "ready")
    open_run(db, PID, 1, "exited")
    leases.acquire(db, PID)  # an edit staging run 2 before record_run
    kept = stage_files(PID, 1)
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["temp_files"] == 0 and all(f.exists() for f in kept)


@pytest.mark.parametrize("where", ["inputs", "prompts"])
def test_an_entry_that_is_not_a_run_name_is_left_and_reported_incomplete(
    db: store.Store, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    raw(db, PID, "failed", finished=old(1))
    open_run(db, PID, 1, "exited")
    files = stage_files(PID, 1)
    stray = gateway.state_dir() / where / PID / "notarun.txt"
    stray.write_text("x")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and "cleanup_incomplete" in doc["warnings"] and stray.exists()
    assert not any(f.exists() for f in files)  # the grammar-named files of the run still go


def test_an_unlink_error_marks_incomplete_and_the_other_proposals_are_still_swept(
    db: store.Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for pid in (PID, "sp-bbbbbbbb"):
        raw(db, pid, "failed", finished=old(1))
        open_run(db, pid, 1, "exited")
    files = stage_files(PID, 1) + stage_files("sp-bbbbbbbb", 1)
    real = gateway.unlink_at
    failed: list[str] = []

    def flaky(dir_fd: int, name: str) -> None:
        if not failed:
            failed.append(name)
            raise OSError("disk")
        real(dir_fd, name)

    monkeypatch.setattr(gateway, "unlink_at", flaky)
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and "cleanup_incomplete" in doc["warnings"]
    assert sum(f.exists() for f in files) == 1 and doc["removed"]["temp_files"] == 5


def test_the_outcome_file_of_a_proposal_with_an_open_run_stays(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "failed", finished=old(1))
    open_run(db, PID, 1, "open")
    outcome = gateway.state_dir() / "outcomes" / f"{PID}.json"
    outcome.write_text("{}")
    code, doc, _ = cli(capsys, "prune")
    assert code == 0 and doc["removed"]["temp_files"] == 0 and outcome.exists()


def test_the_outcome_file_of_an_idle_proposal_goes_and_a_stray_name_stays(
    db: store.Store, capsys: pytest.CaptureFixture[str]
) -> None:
    raw(db, PID, "failed", finished=old(1))
    directory = gateway.state_dir() / "outcomes"
    (directory / f"{PID}.json").write_text("{}")
    (directory / f"{PID}.json.bak").write_text("{}")
    code, doc, _ = cli(capsys, "prune")
    assert doc["removed"]["temp_files"] == 1 and (directory / f"{PID}.json.bak").exists()
    assert not (directory / f"{PID}.json").exists()


def test_a_drafting_row_without_a_lease_keeps_its_files_and_an_applies_row_too(
    db: store.Store,
) -> None:
    """Recovery settles such a row first; the sweep itself must still never touch it."""
    from self_improve import statedir

    raw(db, PID, "drafting")
    raw(db, "sp-bbbbbbbb", "stale", finished=old(1))
    add_applies(db, "sp-bbbbbbbb")
    kept = stage_files(PID, 1) + stage_files("sp-bbbbbbbb", 1)
    removed, incomplete = sessioncleanup.sweep_run_files(db, statedir.StateDir(db.path.parent))
    assert (removed, incomplete) == (0, False) and all(f.exists() for f in kept)
