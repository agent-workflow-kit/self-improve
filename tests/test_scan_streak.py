# ruff: noqa: F811, F401
"""``scan``: the wedged-lease report, the failure streak and the ``scan_failing`` attention
(issue #38), through the CLI against a real store and the fakes."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, hooks, leases, proposals, recovery, scanstate, store
from self_improve.commands import cmd_propose
from self_improve.errors import CliError

from . import schemacheck
from .fakes import FakeScript
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    Step,
    candidate,
    fake,
    modes,
    rows,
    set_candidates,
    skill,
    slots,
    step,
    work,
    write_config,
)
from .test_scan import Clock, _hook, clock, counts, expect, lease_ids, run


def setup(work: Path, hook: Path | None = None) -> None:
    """Scan on, room for many calls in one test, optionally one ``post-attention`` hook."""
    document: dict[str, Any] = {
        "scan": {"enabled": True, "max_per_day": 100, "max_per_retro": 100, "max_per_run": 5},
        "limits": {"drafts_per_day": 100},
        "targets": [
            {"path": str(skill(work, n)), "class": "skill", "name": n} for n in ("alpha", "beta")
        ],
    }
    if hook is not None:
        document["hooks"] = {
            "post-attention": [
                {"cmd": f"stdin {hook}; count {hook}.count"},
            ]
        }
    write_config(Path(os.environ["HOME"]), json.dumps(document))


def state() -> tuple[Any, ...]:
    with store.open_store() as db:
        row = db.conn.execute(
            "SELECT consecutive_failures, first_failure_at, last_failure_at, wedged_lease "
            "FROM scan_state WHERE id = 1"
        ).fetchone()
    return (0, None, None, None) if row is None else tuple(row)


def streak() -> int:
    return int(state()[0])


def fired(hook: Path) -> int:
    counter = Path(f"{hook}.count")
    return len(counter.read_text().splitlines()) if counter.exists() else 0


class Model:
    """The model step: ``ok``, ``fail`` (``no_artifact``) or ``timeout`` (``session_timeout``)."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.ok = Step()

    def __call__(self, prepared: Any) -> None:
        if self.mode == "ok":
            self.ok(prepared)
            return
        reason = "session_timeout" if self.mode == "timeout" else "no_artifact"
        with prepared.db.write() as tx:
            proposals.transition(
                tx, prepared.row.id, "draft_failed", lease=prepared.lease, reason=reason
            )
        leases.release(prepared.db, prepared.lease)
        raise CliError(
            f"failed.{reason}" if reason == "no_artifact" else "session_ended.session_timeout"
        )


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Model:
    m = Model()
    monkeypatch.setattr(cmd_propose, "model_step", m)
    return m


class Driver:
    """One scan call per ``call``: every call has one new candidate (the retro is rescanned)."""

    def __init__(self, fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
        self.fake, self.capsys, self.n = fake, capsys, 0

    def call(self, *, fresh: bool = True) -> tuple[int, Any, str]:
        if fresh:
            self.n += 1
            set_candidates(self.fake, candidate(f"c{self.n}", "alpha"))
            with store.open_store() as db, db.write() as tx:
                tx.execute("DELETE FROM scanned_retros")
        return run(self.capsys)


@pytest.fixture
def drive(fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> Driver:
    return Driver(fake, capsys)


# --- the streak table ---------------------------------------------------------------------------


def test_a_failed_draft_counts_and_a_later_success_resets(
    drive: Driver, model: Model, work: Path, fake_shell: Path
) -> None:
    setup(work)
    model.mode = "fail"
    assert drive.call()[0] == 0 and streak() == 1
    first = state()[1]
    assert first is not None and state()[2] == first
    drive.call()
    assert streak() == 2 and state()[1] == first  # first_failure_at is kept
    assert state()[2] >= first
    model.mode = "ok"
    drive.call()
    assert state()[:3] == (0, None, None)


def test_a_call_with_one_failed_and_one_good_draft_resets(
    drive: Driver, model: Model, fake: FakeScript, work: Path, fake_shell: Path
) -> None:
    setup(work)
    model.mode = "fail"
    drive.call()
    assert streak() == 1
    set_candidates(fake, candidate("c8", "alpha"), candidate("c9", "alpha"))
    with store.open_store() as db, db.write() as tx:
        tx.execute("DELETE FROM scanned_retros")
    seen: list[str] = []

    def mixed(prepared: Any) -> None:
        seen.append(prepared.row.data["candidate_id"])
        model.mode = "fail" if len(seen) == 1 else "ok"
        model(prepared)

    cmd_propose.model_step = mixed  # restored by the fixture's monkeypatch of model_step
    code, doc, _ = run(drive.capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, failed=1)
    assert state()[:3] == (0, None, None)


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (["fail", "fail", "ok", "fail"], [1, 2, 0, 1]),
        (["fail", "idle", "fail", "fail"], [1, 1, 2, 3]),
        (["fail", "fail", "already"], [1, 2, 2]),
        (["fail", "unresolved", "fail"], [1, 1, 2]),
        (["fail", "hard", "hard", "ok"], [1, 2, 3, 0]),
        (["fail", "hard", "idle"], [1, 2, 2]),
        (["hard", "fail"], [1, 2]),
    ],
)
def test_the_streak_table(
    steps: list[str],
    expected: list[int],
    drive: Driver,
    model: Model,
    fake: FakeScript,
    work: Path,
    fake_shell: Path,
) -> None:
    setup(work)
    seen: list[int] = []
    for name in steps:
        model.mode = "fail" if name in ("fail", "hard") else "ok"
        if name == "hard":
            fake.fail("session-audit", "retro_list", code=1)
            code, _, _ = drive.call(fresh=False)
            assert code == 12
            fake.script("session-audit", "retro_list", {})
        elif name == "idle":
            code, _, _ = drive.call(fresh=False)  # the retro is complete: nothing to do
            assert code == 22
        elif name == "already":
            with store.open_store() as db:
                leases.acquire(db, "scan")
            code, _, _ = drive.call(fresh=False)
            assert code == 0
            with store.open_store() as db, db.write() as tx:
                tx.execute("DELETE FROM leases WHERE object_id = 'scan'")
        elif name == "unresolved":
            set_candidates(fake, candidate("c7", "no such target"))
            with store.open_store() as db, db.write() as tx:
                tx.execute("DELETE FROM scanned_retros")
            code, doc, _ = drive.call(fresh=False)
            assert code == 0 and doc["unresolved"] == 1
        else:
            assert drive.call()[0] == 0
        seen.append(streak())
    assert seen == expected


def test_a_dry_run_never_touches_the_streak(
    drive: Driver, model: Model, work: Path, fake_shell: Path
) -> None:
    setup(work)
    model.mode = "fail"
    drive.call()
    drive.fake.fail("session-audit", "retro_list", code=1)
    code, _, _ = run(drive.capsys, "--dry-run")
    assert code == 12 and streak() == 1


def test_a_lost_scan_lease_changes_nothing(
    drive: Driver, model: Model, work: Path, fake_shell: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(work)

    def steal_then_fail(prepared: Any) -> None:
        with prepared.db.write() as tx:
            tx.execute("UPDATE leases SET token = 'taken' WHERE object_id = 'scan'")
        model.mode = "fail"
        model(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", steal_then_fail)
    code, doc, _ = drive.call()
    assert code == 0 and doc["drafted"] == 1
    assert state()[:3] == (0, None, None)
    assert lease_ids() == ["scan"]  # the new holder keeps its row


def test_deadline_caused_timeouts_are_neutral(
    drive: Driver,
    model: Model,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work)
    with store.open_store() as db, db.write() as tx:
        tx.execute(
            "INSERT INTO scan_state (id, consecutive_failures, first_failure_at, last_failure_at)"
            " VALUES (1, 2, '2026-01-01T00:00:00.000000Z', '2026-01-02T00:00:00.000000Z')"
        )
    _hook(monkeypatch, lambda tick: setattr(clock, "now", clock.now + 22 * 60))
    model.mode = "timeout"  # the run got 8 minutes: scan's own deadline ended it
    code, doc, _ = drive.call()
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1, failed=1)
    assert state()[:3] == (2, "2026-01-01T00:00:00.000000Z", "2026-01-02T00:00:00.000000Z")


def test_a_timeout_of_a_full_length_run_counts(
    drive: Driver, model: Model, work: Path, fake_shell: Path, clock: Clock
) -> None:
    setup(work)
    model.mode = "timeout"
    drive.call()
    assert streak() == 1


def test_a_deadline_timeout_beside_a_real_failure_still_counts_the_failure(
    drive: Driver,
    model: Model,
    fake: FakeScript,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "alpha"))
    seen: list[str] = []

    def two(prepared: Any) -> None:
        seen.append(prepared.row.data["candidate_id"])
        if len(seen) == 1:
            clock.now += 22 * 60  # the first run used most of the window
            model.mode = "fail"
        else:
            model.mode = "timeout"  # the second one got only the time left
        model(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", two)
    code, doc, _ = run(drive.capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, failed=2)
    assert streak() == 1


# --- scan_failing -------------------------------------------------------------------------------


def test_scan_failing_fires_once_per_streak_with_timestamps_only(
    drive: Driver, model: Model, work: Path, fake_shell: Path, tmp_path: Path
) -> None:
    hook = tmp_path / "hook.json"
    setup(work, hook)
    model.mode = "fail"
    drive.call()
    drive.call()
    assert fired(hook) == 0
    drive.call()
    assert streak() == 3 and fired(hook) == 1
    payload = json.loads(hook.read_text())
    assert schemacheck.errors(payload, "hooks/post-attention.json") == []
    first, last = state()[1], state()[2]
    assert payload["reason"] == "scan_failing" and payload["object_type"] == "scan"
    assert payload["labels"] == [] and payload["details"] == {
        "consecutive_failures": 3,
        "first_failed_at": first,
        "last_failed_at": last,
    }
    assert set(payload) == {
        "tool", "hook", "object_type", "object_id", "event_id", "labels",
        "reads_third_party", "tainted", "reason", "details",
    }  # fmt: skip
    drive.call()
    drive.call()
    assert streak() == 5 and fired(hook) == 1  # once per streak
    model.mode = "ok"
    drive.call()
    model.mode = "fail"
    for _ in range(3):
        drive.call()
    assert fired(hook) == 2  # a new streak fires again


def test_the_hook_runs_after_the_lease_is_released_and_its_failure_changes_nothing(
    drive: Driver,
    model: Model,
    work: Path,
    fake_shell: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = tmp_path / "hook.json"
    setup(work, hook)
    write_config(
        Path(os.environ["HOME"]),
        json.dumps(
            {
                "scan": {"enabled": True, "max_per_day": 100, "max_per_retro": 100},
                "limits": {"drafts_per_day": 100},
                "targets": [{"path": str(skill(work, "alpha")), "class": "skill", "name": "alpha"}],
                "hooks": {"post-attention": [{"cmd": "exit 1"}]},
            }
        ),
    )
    seen: list[bool] = []
    real = hooks.run_post

    def spy(*a: Any, **kw: Any) -> None:
        with store.open_store() as db:
            seen.append(leases.is_live(db, "scan"))
        real(*a, **kw)

    monkeypatch.setattr(hooks, "run_post", spy)
    model.mode = "fail"
    for _ in range(3):
        assert drive.call()[0] == 0  # a vetoing post hook does not change the exit status
    assert seen == [False]


def test_a_hook_that_cannot_be_built_does_not_fail_the_scan(
    drive: Driver, model: Model, work: Path, fake_shell: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    setup(work, tmp_path / "hook.json")

    def boom(*a: Any, **kw: Any) -> None:
        raise RuntimeError("payload")

    monkeypatch.setattr(hooks, "scan_failing_payload", boom)
    model.mode = "fail"
    for _ in range(3):
        assert drive.call()[0] == 0
    assert streak() == 3


# --- the wedged lease ---------------------------------------------------------------------------


def hold(age: timedelta, *, expires_in: int = 100, token: str | None = None) -> str:
    """A live-looking ``scan`` lease started ``age`` ago; returns its token."""
    with store.open_store() as db:
        lease = leases.acquire(db, "scan")
        started = store.format_ts(gateway.now() - age)
        expires = store.format_ts(gateway.now() + timedelta(seconds=expires_in))
        with db.write() as tx:
            tx.execute(
                "UPDATE leases SET started_at = ?, expires_at = ?, token = COALESCE(?, token) "
                "WHERE object_id = 'scan'",
                (started, expires, token),
            )
    return token or lease.token


def lease_row() -> tuple[Any, ...] | None:
    with store.open_store() as db:
        row = db.conn.execute(
            "SELECT token, holder_pid, started_at, expires_at FROM leases WHERE object_id='scan'"
        ).fetchone()
    return None if row is None else tuple(row)


def test_a_wedged_lease_is_reported_once_per_lease_id_and_counted_once(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    hold(timedelta(hours=2, seconds=5))
    before = lease_row()
    code, doc, _ = drive.call()
    assert code == 0 and doc["warnings"] == ["already_running", "scan_wedged"]
    assert streak() == 1 and state()[3] is not None and drive.fake.calls("session-audit") == []
    code, doc, _ = drive.call(fresh=False)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert streak() == 1  # not reported or counted again for the same lease
    assert lease_row() == before  # report only: the lease is never touched


def test_the_report_names_no_lease_token(drive: Driver, work: Path, fake_shell: Path) -> None:
    setup(work)
    token = hold(timedelta(hours=3))
    drive.call()
    assert token not in str(state())


def test_a_different_wedged_lease_is_reported_again(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    hold(timedelta(hours=3))
    drive.call()
    with store.open_store() as db, db.write() as tx:
        tx.execute("DELETE FROM leases WHERE object_id = 'scan'")
    hold(timedelta(hours=4))
    code, doc, _ = drive.call(fresh=False)
    assert "scan_wedged" in doc["warnings"] and streak() == 2


def test_a_lease_just_under_two_hours_is_not_wedged(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    hold(timedelta(hours=1, minutes=59))
    code, doc, _ = drive.call()
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert state()[:3] == (0, None, None)


def test_a_lease_started_in_the_future_is_not_wedged(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    hold(timedelta(hours=-5))
    code, doc, _ = drive.call()
    assert doc["warnings"] == ["already_running"] and streak() == 0


def test_an_expired_old_lease_is_taken_over_and_recovered_not_reported(
    drive: Driver, model: Model, work: Path, fake_shell: Path
) -> None:
    """A kill during ``scan`` leaves a lease that expires; the next call takes it over."""
    setup(work)
    hold(timedelta(hours=5), expires_in=-30)
    code, doc, _ = drive.call()
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1)
    assert doc["warnings"] == [] and state()[:3] == (0, None, None) and lease_ids() == []


def test_a_lease_that_is_released_meanwhile_is_not_reported(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    with store.open_store() as db:
        assert scanstate.report_wedge(db).reported is False  # no lease row at all
    assert state()[:3] == (0, None, None)


def test_a_dry_run_reports_nothing_and_writes_nothing(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    hold(timedelta(hours=3))
    code, doc, _ = run(drive.capsys, "--dry-run")
    assert code == 0 and "scan_wedged" not in doc["warnings"]
    assert state()[:3] == (0, None, None)


def test_a_wedge_report_is_the_third_failure_that_fires_the_attention(
    drive: Driver, model: Model, work: Path, fake_shell: Path, tmp_path: Path
) -> None:
    hook = tmp_path / "hook.json"
    setup(work, hook)
    model.mode = "fail"
    drive.call()
    drive.call()
    hold(timedelta(hours=3))
    code, _, _ = drive.call(fresh=False)
    assert code == 0 and streak() == 3 and fired(hook) == 1
    assert schemacheck.errors(json.loads(hook.read_text()), "hooks/post-attention.json") == []


def test_an_unparsable_started_at_is_not_a_wedge(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    setup(work)
    hold(timedelta(0))
    with store.open_store() as db, db.write() as tx:
        tx.execute("UPDATE leases SET started_at = 'garbage' WHERE object_id = 'scan'")
    code, doc, _ = drive.call()
    assert code == 0 and doc["warnings"] == ["already_running"] and streak() == 0


def test_a_held_prune_lease_is_already_running_and_changes_no_streak(
    work: Path, fake_shell: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from self_improve.cli import main

    setup(work)
    with store.open_store() as db:
        leases.acquire(db, "prune")
    capsys.readouterr()
    assert main(["prune"]) == 0
    assert "already running" in capsys.readouterr().out and streak() == 0


# --- the bookkeeping itself ---------------------------------------------------------------------


def test_the_streak_write_is_fenced_on_the_lease_token() -> None:
    with store.open_store() as db:
        lease = leases.acquire(db, "scan")
        with db.write() as tx:
            tx.execute("UPDATE leases SET token = 'taken' WHERE object_id = 'scan'")
        assert scanstate.settle(db, lease, failure=True, success=False) is None
    assert state()[:3] == (0, None, None)


def test_settle_returns_the_streak_only_at_exactly_three() -> None:
    with store.open_store() as db:
        lease = leases.acquire(db, "scan")
        outcomes = [scanstate.settle(db, lease, failure=True, success=False) for _ in range(5)]
    assert [o is not None for o in outcomes] == [False, False, True, False, False]
    assert outcomes[2] is not None and outcomes[2].count == 3
