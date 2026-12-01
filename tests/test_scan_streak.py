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

from self_improve import gateway, hooks, leases, proposals, recovery, scanstate, sigexit, store
from self_improve.commands import cmd_propose, cmd_scan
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


@pytest.fixture(autouse=True)
def only_scan_attention(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests count the ``scan_failing`` hook runs; the per-proposal ``post-attention`` of the
    drafts a scan makes (issue #40, ``tests/test_hook_payloads.py``) is out of their scope."""
    monkeypatch.setattr(hooks, "fire_post_attention", lambda *_a, **_k: None)


def setup(work: Path, hook: Path | None = None, draft_timeout: str | None = None) -> None:
    """Scan on, room for many calls in one test, optionally one ``post-attention`` hook and a
    ``draft.timeout``."""
    document: dict[str, Any] = {
        "scan": {"enabled": True, "max_per_day": 100, "max_per_retro": 100, "max_per_run": 5},
        "limits": {"drafts_per_day": 100},
        "targets": [
            {"path": str(skill(work, n)), "class": "skill", "name": n} for n in ("alpha", "beta")
        ],
    }
    if draft_timeout is not None:
        document["draft"] = {"timeout": draft_timeout}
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
        self.end_reason = "timeout"
        """The end reason the ``runs`` row of a ``timeout`` run records."""

    def __call__(self, prepared: Any) -> None:
        if self.mode == "ok":
            self.ok(prepared)
            return
        reason = "session_timeout" if self.mode == "timeout" else "no_artifact"
        with prepared.db.write() as tx:
            if self.mode == "timeout":
                tx.execute(
                    "INSERT INTO runs (proposal_id, run_number, kind, state, outcome, end_reason)"
                    " VALUES (?, 1, 'draft', 'exited', 'timeout', ?)",
                    (prepared.row.id, self.end_reason),
                )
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


def two_candidates(
    fake: FakeScript, model: Model, clock: Clock, monkeypatch: pytest.MonkeyPatch, *, first: str
) -> None:
    """Two candidates: the first run (``first`` mode) uses 22 minutes, the second one times out
    with only the time left (a later candidate in the same call, cut by scan's own deadline)."""
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "alpha"))
    seen: list[str] = []

    def step(prepared: Any) -> None:
        seen.append(prepared.row.data["candidate_id"])
        if len(seen) == 1:
            clock.now += 22 * 60
            model.mode = first
        else:
            model.mode = "timeout"
        model(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", step)


def deadline_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The ``deadline_timeouts`` of each call's report, as the streak settle sees it."""
    seen: list[int] = []
    real = cmd_scan._settle

    def spy(inv: Any, db: Any, lease: Any, report: Any) -> Any:
        seen.append(report.deadline_timeouts)
        return real(inv, db, lease, report)

    monkeypatch.setattr(cmd_scan, "_settle", spy)
    return seen


def test_deadline_caused_timeouts_are_neutral(
    drive: Driver,
    model: Model,
    fake: FakeScript,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work)
    two_candidates(fake, model, clock, monkeypatch, first="ok")
    seen = deadline_timeouts(monkeypatch)
    code, doc, _ = run(drive.capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, failed=1)
    assert seen == [1]  # the second run got 8 minutes: scan's own deadline ended it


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


# --- round 1 review (issue #38) -----------------------------------------------------------------


def preset(count: int) -> None:
    """A stored streak of ``count`` failures."""
    with store.open_store() as db, db.write() as tx:
        tx.execute(
            "INSERT OR REPLACE INTO scan_state (id, consecutive_failures, first_failure_at,"
            " last_failure_at) VALUES (1, ?, '2026-01-01T00:00:00.000000Z',"
            " '2026-01-02T00:00:00.000000Z')",
            (count,),
        )


@pytest.mark.parametrize("timeout", ["45m", "30m"])
def test_a_first_run_timeout_counts_when_draft_timeout_reaches_the_deadline(
    timeout: str, drive: Driver, model: Model, work: Path, fake_shell: Path, clock: Clock
) -> None:
    setup(work, draft_timeout=timeout)
    model.mode = "timeout"  # the run got the most an uncut call could give (30 minutes)
    drive.call()
    assert streak() == 1


def test_a_long_draft_timeout_cut_by_the_remaining_deadline_is_neutral(
    drive: Driver,
    model: Model,
    fake: FakeScript,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work, draft_timeout="45m")
    two_candidates(fake, model, clock, monkeypatch, first="ok")
    seen = deadline_timeouts(monkeypatch)
    run(drive.capsys)
    assert seen == [1]


@pytest.mark.parametrize("timeout", ["45m", "30m"])
def test_the_first_run_of_a_call_is_never_neutral_whatever_the_pre_run_overhead(
    timeout: str,
    drive: Driver,
    model: Model,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work, draft_timeout=timeout)
    _hook(monkeypatch, lambda tick: setattr(clock, "now", clock.now + 7))  # retro show, hooks
    model.mode = "timeout"
    seen = deadline_timeouts(monkeypatch)
    drive.call()
    assert seen == [0] and streak() == 1


def test_a_timeout_cut_by_less_than_a_second_still_counts(
    drive: Driver,
    model: Model,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work, draft_timeout="30m")
    _hook(monkeypatch, lambda tick: setattr(clock, "now", clock.now + 0.5))
    model.mode = "timeout"
    drive.call()
    assert streak() == 1


def test_a_max_turns_end_with_a_shortened_timeout_counts_as_a_failure(
    drive: Driver,
    model: Model,
    fake: FakeScript,
    work: Path,
    fake_shell: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(work)
    two_candidates(fake, model, clock, monkeypatch, first="ok")
    model.end_reason = "max_turns"  # outcome ``timeout`` also covers the turn limit
    seen = deadline_timeouts(monkeypatch)
    run(drive.capsys)
    assert seen == [0]


def test_a_store_error_while_reporting_a_wedge_is_still_already_running(
    drive: Driver, work: Path, fake_shell: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(work)
    hold(timedelta(hours=3))

    def boom(db: Any) -> Any:
        raise CliError("failed.store_unwritable")

    monkeypatch.setattr(scanstate, "report_wedge", boom)
    code, doc, err = drive.call()
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert "scan_wedged" not in err and streak() == 0


def test_a_recovery_that_raises_counts_as_a_hard_failure(
    drive: Driver, work: Path, fake_shell: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook = tmp_path / "hook.json"
    setup(work, hook)

    def boom(*a: Any, **kw: Any) -> Any:
        raise CliError("failed.store_unwritable")

    monkeypatch.setattr(recovery, "recover_all", boom)
    for expected in (1, 2, 3):
        code, _, _ = drive.call(fresh=False)
        assert code == 12 and streak() == expected
        assert lease_ids() == []
    assert fired(hook) == 1


def test_an_unexpected_error_outside_the_loop_counts_and_is_re_raised(
    drive: Driver, work: Path, fake_shell: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(work)

    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(recovery, "recover_all", boom)
    code, _, _ = drive.call(fresh=False)
    assert code == 1 and streak() == 1 and lease_ids() == []


def test_a_signal_releases_the_scan_lease_and_leaves_the_streak(
    drive: Driver, work: Path, fake_shell: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(work)
    preset(2)

    def term(*a: Any, **kw: Any) -> Any:
        raise sigexit.SignalExit(143)

    monkeypatch.setattr(recovery, "recover_all", term)
    code, _, _ = drive.call(fresh=False)
    assert code == 143 and streak() == 2 and lease_ids() == []


def test_a_killed_scan_leaves_a_drafting_row_that_the_next_call_recovers(
    drive: Driver, model: Model, work: Path, fake_shell: Path
) -> None:
    setup(work)
    preset(1)
    drive.call()  # one ok draft; the streak resets
    assert streak() == 0
    with store.open_store() as db:
        pid = db.conn.execute("SELECT id FROM proposals").fetchone()[0]
        with db.write() as tx:  # what a SIGKILL mid-run leaves: drafting, no proposal lease
            tx.execute("UPDATE proposals SET state = 'drafting' WHERE id = ?", (pid,))
            tx.execute("DELETE FROM leases")
    hold(timedelta(minutes=10), expires_in=-30)  # the dead scan's lapsed lease
    code, _, _ = drive.call()
    assert code == 0
    with store.open_store() as db:
        states = {r[0] for r in db.conn.execute("SELECT state FROM proposals WHERE id = ?", (pid,))}
    assert states != {"drafting"} and lease_ids() == []
    assert streak() == 0  # the recovered row is not a failure of this call


def test_a_vetoing_pre_draft_hook_counts_as_a_failed_draft(
    drive: Driver, work: Path, fake_shell: Path
) -> None:
    write_config(
        Path(os.environ["HOME"]),
        json.dumps(
            {
                "scan": {"enabled": True, "max_per_day": 100, "max_per_retro": 100},
                "limits": {"drafts_per_day": 100},
                "targets": [{"path": str(skill(work, "alpha")), "class": "skill", "name": "alpha"}],
                "hooks": {"pre-draft": [{"cmd": "exit 1"}]},
            }
        ),
    )
    code, doc, _ = drive.call()
    assert code == 0 and doc["failed"] == 1 and streak() == 1


def test_a_hard_error_beside_a_successful_draft_counts(
    drive: Driver, model: Model, fake: FakeScript, work: Path, fake_shell: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    setup(work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "alpha"))
    real = cmd_propose.run_candidate
    seen: list[str] = []

    def one_then_hard(call: Any, cid: str) -> Any:
        seen.append(cid)
        if len(seen) == 2:
            raise CliError("failed.launch_settings_mismatch")
        return real(call, cid)

    monkeypatch.setattr(cmd_propose, "run_candidate", one_then_hard)
    code, _, _ = run(drive.capsys)
    assert seen == ["c1", "c2"] and code == 12
    assert streak() == 1  # one good draft does not hide the hard error


def test_a_per_row_recovery_failure_that_recovery_notes_is_not_a_failure(
    drive: Driver, model: Model, work: Path, fake_shell: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from self_improve import apply

    setup(work)
    drive.call()  # one ok draft; the retro is complete afterwards
    preset(1)

    def noted(*a: Any, **kw: Any) -> Any:
        report = apply.Recovery()
        report.notes.append("warning: a row could not be settled")
        return report

    monkeypatch.setattr(recovery, "recover_all", noted)
    code, _, _ = drive.call(fresh=False)
    assert code == 22 and streak() == 1  # nothing to do: the streak is untouched


def test_report_wedge_counts_one_lease_once() -> None:
    hold(timedelta(hours=3))
    with store.open_store() as db:
        assert scanstate.report_wedge(db).reported is True
        assert scanstate.report_wedge(db).reported is False
    assert streak() == 1


def test_report_wedge_checks_the_lease_again_inside_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hold(timedelta(hours=3))
    real = scanstate._wedged
    calls: list[int] = []

    def renewed_between(row: Any, now: Any) -> bool:
        verdict = real(row, now)
        calls.append(1)
        if len(calls) == 1:  # the holder renews/replaces its lease between the read and the write
            with store.open_store() as other, other.write() as tx:
                tx.execute(
                    "UPDATE leases SET started_at = ? WHERE object_id = 'scan'",
                    (store.format_ts(gateway.now()),),
                )
        return verdict

    monkeypatch.setattr(scanstate, "_wedged", renewed_between)
    with store.open_store() as db:
        assert scanstate.report_wedge(db).reported is False
    assert len(calls) == 2 and state()[:3] == (0, None, None) and state()[3] is None
