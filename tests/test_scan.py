# ruff: noqa: F811, F401
"""``scan``: the loop, the filters, the slots, the budgets, the deadline and the lease, through the
CLI against a real store and the fakes (the model step is a stand-in unless a test says so)."""

from __future__ import annotations

import ast
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from self_improve import (
    gateway,
    hooks,
    leases,
    proposals,
    recovery,
    retro,
    scan,
    session,
    sigexit,
    store,
)
from self_improve.cli import main
from self_improve.commands import cmd_propose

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

SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"
NEW, OLD, OLDEST = "ra-aaaaaaab", "ra-aaaaaaac", "ra-aaaaaaad"
"""Retro ids; ``retro list`` is newest first, so scan reads OLDEST, then OLD, then NEW."""


def config(
    work: Path,
    names: tuple[str, ...] = ("alpha", "beta", "gamma"),
    limits: dict[str, Any] | None = None,
    **scan: Any,
) -> None:
    """A config that enables scan and maps each name to a skill under ``work``."""
    entries = [{"path": str(skill(work, name)), "class": "skill", "name": name} for name in names]
    document: dict[str, Any] = {"scan": {"enabled": True, **scan}, "targets": entries}
    if limits is not None:
        document["limits"] = limits
    write_config(Path(os.environ["HOME"]), json.dumps(document))


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any, str]:
    capsys.readouterr()
    code = main(["scan", *argv, "--json"])
    out = capsys.readouterr()
    text = out.out.strip()
    return code, (json.loads(text) if text else None), out.err


COUNTS = ("retros", "drafted", "unresolved", "failed", "skipped", "filtered", "capped", "deferred")


def counts(doc: dict[str, Any]) -> dict[str, int]:
    assert schemacheck.errors(doc, "cli/scan.json") == []
    return {name: doc[name] for name in COUNTS}


def expect(**given: int) -> dict[str, int]:
    return {name: given.get(name, 0) for name in COUNTS}


def retro_rows(fake: FakeScript, *ids: str) -> None:
    fake.retros(*ids)


def scanned() -> list[tuple[Any, ...]]:
    with store.open_store() as db:
        return db.conn.execute(
            "SELECT retro_id, complete, slots, failures FROM scanned_retros ORDER BY retro_id"
        ).fetchall()


def lease_ids() -> list[str]:
    with store.open_store() as db:
        return [r[0] for r in db.conn.execute("SELECT object_id FROM leases ORDER BY 1")]


def seed_slots(count: int, source: str = "manual") -> None:
    day = gateway.now().strftime("%Y-%m-%d")
    with store.open_store() as db, db.write() as tx:
        tx.execute(
            "INSERT INTO draft_slots (day, source, count) VALUES (?, ?, ?) "
            "ON CONFLICT (day, source) DO UPDATE SET count = count + excluded.count",
            (day, source, count),
        )


def plan_checks(fake: FakeScript) -> int:
    return len([c for c in fake.calls("claude-session") if c["step"] == "start_dry_run"])


def shows(fake: FakeScript) -> int:
    return len([c for c in fake.calls("session-audit") if c["step"] == "retro_show"])


@pytest.fixture
def three(fake: FakeScript, work: Path) -> None:
    """One retro with three resolvable candidates and the default config."""
    config(work)
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )


# --- switches and preflight ---------------------------------------------------------------------


def test_scan_is_off_by_default_and_reads_nothing(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, err = run(capsys)
    assert code == 22 and doc["error"]["details"]["reason"] == "scan_disabled"
    assert fake.calls("session-audit") == [] and not gateway.state_dir().exists()
    capsys.readouterr()
    code = main(["scan", "--quiet"])
    out = capsys.readouterr()
    assert code == 22 and out.out == "" and out.err == ""


@pytest.mark.parametrize("sandbox", ["preferred", '"off"'])
def test_a_lowered_sandbox_exits_12_before_any_retro_is_read(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str], sandbox: str
) -> None:
    write_config(
        Path(os.environ["HOME"]), f"scan: {{enabled: true}}\ndraft: {{sandbox: {sandbox}}}\n"
    )
    code, doc, _ = run(capsys)
    assert code == 12 and doc["error"]["details"]["reason"] == "sandbox_lowered"
    assert fake.calls("session-audit") == [] and step.seen == []
    assert not [c for c in fake.calls("claude-session") if c["step"] != "version"]


def test_a_denied_draft_tool_is_config_invalid_before_any_slot(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(
        Path(os.environ["HOME"]),
        "scan: {enabled: true}\ndraft: {tools: [Read, Write, WebFetch]}\n",
    )
    code, doc, _ = run(capsys)
    assert code == 2 and doc["error"]["details"]["field"] == "draft.tools"
    assert fake.calls("session-audit") == [] and slots() == 0


@pytest.mark.parametrize("value", ["0", "101", "x"])
def test_limit_is_one_to_one_hundred(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    config(work)
    code, _, _ = run(capsys, "--limit", value)
    assert code == 2 and fake.calls("session-audit") == []


# --- the loop -----------------------------------------------------------------------------------


def test_one_retro_is_drafted_and_completed_and_never_read_again(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == []
    assert counts(doc) == expect(retros=1, drafted=3)
    assert [p["candidate_id"] for p in doc["proposals"]] == ["c1", "c2", "c3"]
    assert len(step.seen) == 3 and slots() == 3 and lease_ids() == []
    assert scanned() == [(RETRO, 1, 3, 0)]
    before = shows(fake)
    code, doc, _ = run(capsys)
    assert code == 22 and doc["error"]["details"]["reason"] == "no_new_candidates"
    assert shows(fake) == before and len(step.seen) == 3  # a complete retro is not read again


def test_the_list_call_is_the_documented_one_and_retros_are_read_oldest_first(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    retro_rows(fake, NEW, OLD, OLDEST)
    code, doc, _ = run(capsys, "--limit", "1")
    assert code == 0 and counts(doc) == expect(retros=2, drafted=1, deferred=2)
    listed = [c for c in fake.calls("session-audit") if c["step"] == "retro_list"]
    assert listed[0]["argv"] == ["retro", "list", "--state", "done", "--limit", "1000", "--json"]
    assert [c["argv"][2] for c in fake.calls("session-audit") if c["step"] == "retro_show"] == [
        OLDEST,
        OLD,
    ]


def test_superseded_and_unlisted_retros_are_skipped(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    retro_rows(fake, NEW, OLD)
    fake.script(
        "session-audit",
        "retro_list",
        {
            "doc": {
                "retros": [
                    {**_row(NEW), "superseded": True},
                    _row(OLD),
                ]
            }
        },
    )
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1)
    assert [c["argv"][2] for c in fake.calls("session-audit") if c["step"] == "retro_show"] == [OLD]


def _row(retro_id: str) -> dict[str, Any]:
    from .test_retro import row

    return row(id=retro_id)


def test_a_truncated_list_warns(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("session-audit", "retro_list", {"doc": {"truncated": True}})
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["retro_list_truncated"]


def test_at_most_twenty_retros_are_shown_per_call(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, max_per_run=100, max_per_retro=5, max_per_day=100)
    write_limits = {"limits": {"drafts_per_day": 100}}
    document = json.loads(
        (Path(os.environ["HOME"]) / ".config/self-improve/config.yaml").read_text()
    )
    write_config(Path(os.environ["HOME"]), json.dumps({**document, **write_limits}))
    ids = [f"ra-bbbbbb{a}{b}" for a in "abcd" for b in "abcdefg"][:25]
    set_candidates(fake, candidate("c1", "alpha"))
    retro_rows(fake, *ids)
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=20, drafted=20, deferred=5)
    assert shows(fake) == 20


# --- filters ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scan", "expected"),
    [
        ({"risk": ["high"]}, expect(retros=1, filtered=1)),
        ({"classes": ["config"]}, expect(retros=1, filtered=1)),
    ],
)
def test_risk_and_class_filters_store_nothing(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    scan: dict[str, Any],
    expected: dict[str, int],
) -> None:
    config(work, **scan)
    set_candidates(fake, candidate("c1", "alpha"))
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and slots() == 0 and step.seen == []
    assert scanned() == [(RETRO, 1, 0, 0)]  # complete: a filtered candidate is not revisited


def test_a_filtered_candidate_is_not_revisited_after_a_config_change(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, risk=["high"])
    set_candidates(fake, candidate("c1", "alpha"))
    assert run(capsys)[0] == 22
    config(work, risk=["high", "medium"])
    before = shows(fake)
    assert run(capsys)[0] == 22
    assert shows(fake) == before and rows() == [] and step.seen == []


def test_an_unresolved_candidate_is_stored_without_a_slot_or_a_model_run(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "no such target"))
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, unresolved=1)
    assert [p["state"] for p in doc["proposals"]] == ["unresolved"]
    assert slots() == 0 and step.seen == [] and scanned() == [(RETRO, 1, 0, 0)]


def test_an_existing_proposal_is_skipped_and_costs_nothing(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "--limit", "1")[0] == 0  # c1 only; the retro stays incomplete
    assert scanned() == [(RETRO, 0, 1, 0)]
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, skipped=1)
    assert slots() == 3 and scanned() == [(RETRO, 1, 3, 0)]


@pytest.mark.parametrize(
    ("name", "text", "expected_filtered"),
    [("notes.txt", "hello\n", 1)],
)
def test_a_sensitive_target_is_filtered_with_no_row_slot_or_run(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    text: str,
    expected_filtered: int,
) -> None:
    path = work / name
    path.write_text(text)
    write_config(
        Path(os.environ["HOME"]),
        json.dumps(
            {
                "scan": {"enabled": True},
                "targets": [{"path": str(path), "class": "config", "name": "notes"}],
            }
        ),
    )
    set_candidates(fake, candidate("c1", "notes", "config"))
    code, doc, _ = run(capsys)
    assert code == 22
    assert rows() == [] and slots() == 0 and step.seen == []
    assert not [c for c in fake.calls("claude-session") if c["step"] in ("start", "exec")]


def test_a_refused_target_is_filtered_not_stored_refused(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = work / ".env"
    env.write_text("A=1\n")
    write_config(
        Path(os.environ["HOME"]),
        json.dumps(
            {
                "scan": {"enabled": True},
                "targets": [{"path": str(env), "class": "config", "name": "envfile"}],
            }
        ),
    )
    set_candidates(fake, candidate("c1", "envfile", "config"))
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and slots() == 0 and step.seen == []


def test_the_tier_is_recomputed_at_step_seven_not_taken_from_resolution(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    real = cmd_propose.prepare.checked_target

    def raised(ctx: Any, opener: Any, screen: Any) -> Any:
        found = real(ctx, opener, screen)
        return dataclasses.replace(found, tier="sensitive")  # the tier changed since resolution

    monkeypatch.setattr(cmd_propose.prepare, "checked_target", raised)
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and slots() == 0 and step.seen == []


def test_a_malformed_candidate_is_filtered_and_does_not_fail_the_scan(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    bad = {**candidate("c1", "alpha"), "risk": "catastrophic"}
    set_candidates(fake, bad, candidate("c2", "beta"))
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1, filtered=1)


# --- slots and budgets --------------------------------------------------------------------------


def test_the_per_run_budget_defers_the_rest_and_the_next_call_continues(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, max_per_run=2)
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, deferred=1)
    assert scanned() == [(RETRO, 0, 2, 0)]
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1, skipped=2)
    assert scanned() == [(RETRO, 1, 3, 0)] and slots() == 3


def test_limit_lowers_the_per_call_cap_and_never_raises_it(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = run(capsys, "--limit", "1")
    assert counts(doc) == expect(retros=1, drafted=1, deferred=1)
    code, doc, _ = run(capsys, "--limit", "100")
    assert counts(doc) == expect(retros=1, drafted=2, skipped=1)


def test_the_per_retro_cap_counts_in_total_and_completes_the_retro(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, max_per_retro=2)
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, capped=1)
    assert scanned() == [(RETRO, 1, 2, 0)] and len(rows()) == 2


def test_the_per_day_cap_stops_the_call_and_defers(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, max_per_day=2)
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, deferred=1)
    code, doc, _ = run(capsys)  # the day is spent: nothing new
    assert code == 22 and slots() == 2 and step.seen.__len__() == 2


def test_manual_drafts_share_the_daily_limit_with_scan(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    document = json.loads(
        (Path(os.environ["HOME"]) / ".config/self-improve/config.yaml").read_text()
    )
    document["limits"] = {"drafts_per_day": 3}
    write_config(Path(os.environ["HOME"]), json.dumps(document))
    seed_slots(2, "manual")
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1, deferred=1)
    assert slots() == 3 and len(step.seen) == 1
    assert run(capsys)[0] == 22 and slots() == 3  # the shared limit holds


def test_a_spent_day_ends_the_call_with_no_row(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_slots(20, "manual")
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and slots() == 20 and step.seen == []
    assert scanned() == []  # deferred: the retro stays incomplete (and is not even recorded)
    assert plan_checks(fake) == 0  # refused by admission, before step 8


def test_a_slot_is_spent_by_a_failed_draft_and_a_veto(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config(work, max_per_run=2)
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )

    def failing(prepared: Any) -> None:
        with prepared.db.write() as tx:
            proposals.transition(
                tx, prepared.row.id, "draft_failed", lease=prepared.lease, reason="no_artifact"
            )
        leases.release(prepared.db, prepared.lease)
        from self_improve.errors import CliError

        raise CliError("failed.no_artifact")

    monkeypatch.setattr(cmd_propose, "model_step", failing)
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, failed=2, deferred=1)
    assert slots() == 2 and [r[0] for r in rows("state")] == ["failed", "failed"]


def test_the_in_transaction_retro_cap_holds_against_a_racing_writer(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The cap is enforced where the slot is reserved, so a second writer cannot overspend it."""
    with store.open_store() as db:
        policy = proposals.SlotPolicy("scan", 20, 10, retro_id=RETRO, retro_cap=2)
        for _ in range(2):
            with db.write() as tx:
                proposals.reserve_slot(tx, policy)
        with pytest.raises(proposals.RetroSlotCap):
            with db.write() as tx:
                proposals.reserve_slot(tx, policy)
        total = db.conn.execute("SELECT SUM(count) FROM draft_slots").fetchone()[0]
        assert total == 2  # the refused reservation changed nothing
        assert db.conn.execute("SELECT slots FROM scanned_retros").fetchone()[0] == 2


# --- retro show failures ------------------------------------------------------------------------


def test_a_retro_that_fails_on_three_calls_is_abandoned_with_the_count_kept(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    retro_rows(fake, NEW, OLD)
    fake.script(
        "session-audit",
        "retro_show",
        {"exit": 12},  # OLD fails on call 1
        {"exit": 12},  # call 2 (OLD again)
        {"exit": 12},  # call 3 (OLD again): abandoned
        {"doc": {"candidates": [candidate("c1", "alpha")]}},  # NEW
    )
    for expected_failures in (1, 2):
        code, doc, _ = run(capsys)
        assert code == 12 and scanned() == [(OLD, 0, 0, expected_failures)]
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["retro_abandoned"]
    assert counts(doc) == expect(retros=1, drafted=1)
    assert scanned() == [(NEW, 1, 1, 0), (OLD, 1, 0, 3)]
    assert lease_ids() == []


def test_a_retro_that_is_gone_is_completed_and_the_scan_goes_on(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    retro_rows(fake, NEW, OLD)
    fake.script(
        "session-audit",
        "retro_show",
        {"exit": 10},
        {"doc": {"candidates": [candidate("c1", "alpha")]}},
    )
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1)
    assert scanned() == [(NEW, 1, 1, 0), (OLD, 1, 0, 0)]


def test_a_retro_that_is_no_longer_done_counts_as_a_failure(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    fake.script("session-audit", "retro_show", {"doc": {"state": "running"}})
    code, doc, _ = run(capsys)
    assert code == 12 and scanned() == [(RETRO, 0, 0, 1)] and rows() == []


# --- hard failures ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "step_name", "reason"),
    [
        ("session-audit", "retro_list", "session_audit_error"),
        ("session-audit", "version", "session_audit_error"),
        ("claude-session", "version", "claude_session_error"),
    ],
)
def test_an_unavailable_dependency_is_exit_12_and_the_lease_is_released(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    step_name: str,
    reason: str,
) -> None:
    fake.fail(tool, step_name, code=1)
    code, doc, _ = run(capsys)
    assert code == 12 and doc["error"]["details"]["reason"] == reason
    assert lease_ids() == [] and rows() == [] and slots() == 0


def test_a_failed_launch_plan_check_is_a_hard_failure_that_spends_nothing(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.fail("claude-session", "start_dry_run", code=12)
    code, doc, _ = run(capsys)
    assert code == 12 and rows() == [] and slots() == 0 and lease_ids() == []
    assert not [c for c in fake.calls("claude-session") if c["step"] == "start"]


# --- the lease, recovery and the deadline -------------------------------------------------------


def test_a_held_scan_lease_is_already_running_and_exit_0(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    with store.open_store() as db:
        leases.acquire(db, "scan")
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert counts(doc) == expect() and fake.calls("session-audit") == []
    assert lease_ids() == ["scan"]  # the other holder's row is untouched


def test_recovery_runs_after_the_lease_and_renews_it_between_rows(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def spy(db: Any, state: Any, cfg: Any, *, between: Any = None) -> Any:
        seen["lease_held"] = lease_ids()
        seen["calls"] = fake.calls("session-audit")
        seen["between"] = between() if between is not None else None
        from self_improve import apply

        return apply.Recovery()

    monkeypatch.setattr(recovery, "recover_all", spy)
    assert run(capsys)[0] == 0
    assert seen["lease_held"] == ["scan"] and seen["calls"] == [] and seen["between"] is True


def test_a_lease_lost_during_recovery_ends_the_call_without_reading_a_retro(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def spy(db: Any, state: Any, cfg: Any, *, between: Any = None) -> Any:
        with db.write() as tx:
            tx.execute("UPDATE leases SET token = 'taken' WHERE object_id = 'scan'")
        assert between() is False
        from self_improve import apply

        return apply.Recovery()

    monkeypatch.setattr(recovery, "recover_all", spy)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert fake.calls("session-audit") == [] and rows() == []


def _expires(object_id: str) -> str | None:
    with store.open_store() as db:
        row = db.conn.execute(
            "SELECT expires_at FROM leases WHERE object_id = ?", (object_id,)
        ).fetchone()
    return None if row is None else row[0]


def _steal_scan_lease() -> None:
    with store.open_store() as db, db.write() as tx:
        tx.execute("UPDATE leases SET token = 'taken' WHERE object_id = 'scan'")


def _hook(monkeypatch: pytest.MonkeyPatch, act: Any) -> None:
    """Replace the ``pre-draft`` hooks by ``act(tick)`` (``act`` may call ``tick``)."""
    from self_improve import hooks

    def fake_hook(cfg: Any, row: Any, *, tick: Any = None, **_kw: Any) -> Any:
        act(tick)
        return hooks.HookResult("continue")

    monkeypatch.setattr(cmd_propose.hooks, "run_pre_draft", fake_hook)


def test_the_scan_lease_is_renewed_through_the_session_heartbeat(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``draft_step`` hands scan's tick to the run, whose heartbeat renews both leases."""
    import time

    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    seen: dict[str, Any] = {}

    def fake_run(job: Any, heartbeat: Any, progress: Any) -> Any:
        seen["pid"] = job.proposal_id
        assert job.tick is not None  # Job.tick <- Prepared.tick <- ScanMode.tick
        before = _expires("scan"), _expires(job.proposal_id)
        time.sleep(1.1)
        heartbeat()  # a real ``_Heartbeat``: the proposal lease, then ``job.tick``
        seen["scan"] = (before[0], _expires("scan"))
        seen["proposal"] = (before[1], _expires(job.proposal_id))
        _steal_scan_lease()
        try:
            heartbeat()
        except session.LeaseLost:
            seen["after_lost"] = _expires(job.proposal_id)
            raise
        raise AssertionError("the heartbeat must raise LeaseLost once the scan lease is lost")

    monkeypatch.setattr(session, "_run", fake_run)
    code, doc, _ = run(capsys)
    assert seen["scan"][1] > seen["scan"][0] and seen["proposal"][1] > seen["proposal"][0]
    # R4b: a lost scan lease ends the heartbeat for good: the proposal lease is renewed no more
    # (it lapses and recovery adopts the row); the row stays drafting, nothing is failed.
    assert _expires(seen["pid"]) == seen["after_lost"]
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert counts(doc) == expect(retros=1, skipped=1, deferred=1)
    assert [r[0] for r in rows("state")] == ["drafting"]


def test_a_pre_draft_hook_longer_than_the_renew_interval_renews_the_scan_lease(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    stamps: list[str | None] = []

    def long_hook(tick: Any) -> None:
        stamps.append(_expires("scan"))
        time.sleep(1.1)
        tick()  # what ``hooks.run_pre`` does every RENEW_SECONDS
        stamps.append(_expires("scan"))

    _hook(monkeypatch, long_hook)
    assert run(capsys)[0] == 0
    assert stamps[1] is not None and stamps[0] is not None and stamps[1] > stamps[0]
    assert len(step.seen) == 1


def test_a_scan_lease_lost_during_a_pre_draft_hook_leaves_the_row_drafting(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "beta"))
    attention: list[Any] = []
    monkeypatch.setattr(
        cmd_propose.hooks, "fire_post_attention", lambda *a, **_k: attention.append(a)
    )

    def steal(tick: Any) -> None:
        _steal_scan_lease()
        tick()  # raises LeaseLost through the proposal's heartbeat

    _hook(monkeypatch, steal)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert counts(doc) == expect(retros=1, skipped=1, deferred=1)  # not drafted, not failed
    assert [r[0] for r in rows("state")] == ["drafting"] and step.seen == []
    assert attention == []  # no draft_failed attention
    assert scanned() == [(RETRO, 0, 1, 0)]


def test_a_scan_lease_lost_during_the_plan_check_stores_nothing(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = cmd_propose._Launch.ready
    real_plan = cmd_propose.draft.LaunchGate.start_plan
    ticks: list[Any] = []

    def plan(self: Any, tick: Any = None) -> Any:
        ticks.append(tick)
        return real_plan(self, tick)

    def ready(self: Any, tick: Any = None) -> Any:
        result = real(self, tick)
        _steal_scan_lease()  # lost while the (slow) plan check ran
        return result

    monkeypatch.setattr(cmd_propose.draft.LaunchGate, "start_plan", plan)
    monkeypatch.setattr(cmd_propose._Launch, "ready", ready)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert rows() == [] and slots() == 0 and step.seen == []
    assert ticks and ticks[0] is not None  # the plan check gets scan's tick
    assert counts(doc)["drafted"] == 0


def test_a_scan_lease_lost_during_retro_show_reads_no_candidate(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = retro.show_done

    def show(retro_id: str) -> Any:
        found = real(retro_id)
        _steal_scan_lease()
        return found

    monkeypatch.setattr(retro, "show_done", show)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert counts(doc) == expect(deferred=1)  # the retro was not even counted as read
    assert rows() == [] and slots() == 0 and step.seen == [] and scanned() == []


def test_a_scan_lease_lost_before_a_candidate_stores_nothing_for_it(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = cmd_propose.run_candidate

    def candidate_run(call: Any, cid: str) -> Any:
        out = real(call, cid)
        _steal_scan_lease()
        return out

    monkeypatch.setattr(cmd_propose, "run_candidate", candidate_run)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert len(rows()) == 1 and len(step.seen) == 1  # c2 never reached run_candidate


def test_an_unexpected_exception_ends_the_call_and_the_summary_is_still_logged(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = cmd_propose.run_candidate

    def broken(call: Any, cid: str) -> Any:
        if cid == "c2":
            raise ValueError("a bug")
        return real(call, cid)

    monkeypatch.setattr(cmd_propose, "run_candidate", broken)
    code, doc, _ = run(capsys)
    assert code == 1 and doc["error"]["details"].get("reason", "internal") == "internal"
    assert scanned() == [(RETRO, 0, 1, 0)] and len(rows()) == 1 and lease_ids() == []
    records = []
    for path in gateway.state_dir().rglob("*.jsonl"):
        for line in path.read_text().splitlines():
            record = json.loads(line)
            if "retros" in record and "drafted" in record:
                records.append(record)
    assert len(records) == 1 and records[0]["drafted"] == 1


def test_a_stale_target_while_read_is_filtered_not_a_hard_failure(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from self_improve.errors import CliError

    def stale(*a: Any, **k: Any) -> Any:
        raise CliError("refused.stale")

    monkeypatch.setattr(cmd_propose.prepare, "checked_target", stale)
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and slots() == 0 and step.seen == []
    assert scanned() == [(RETRO, 1, 0, 0)]


def test_a_fresh_parse_budget_serves_every_candidate(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config(work, max_per_run=10, max_per_retro=7, limits={"drafts_per_day": 20})
    set_candidates(fake, *(candidate(f"c{i}", "alpha") for i in range(1, 8)))
    inner = Step()
    budgets: list[Any] = []

    def big_parse(prepared: Any) -> None:
        budgets.append(prepared.budget)
        text = json.dumps({"i": prepared.row.data["candidate_id"], "pad": "x" * 160_000})
        prepared.budget.parse("json", text, max_bytes=1_000_000)  # 7 x 160 KB > 1 MiB if shared
        inner(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", big_parse)
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=7)
    assert len({id(b) for b in budgets}) == 7


def test_every_retro_show_attempt_counts_toward_the_cap_of_twenty(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    ids = [f"ra-bbbbbb{a}{b}" for a in "abcd" for b in "abcdefg"]
    assert len(ids) == 28
    retro_rows(fake, *ids)
    fake.script("session-audit", "retro_show", {"exit": 10})
    code, doc, _ = run(capsys)
    assert code == 22 and shows(fake) == 20


def test_recovery_time_does_not_shrink_the_scan_window(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
) -> None:
    def slow_recovery(db: Any, state: Any, cfg: Any, *, between: Any = None) -> Any:
        clock.now += 25 * 60
        from self_improve import apply

        return apply.Recovery()

    monkeypatch.setattr(recovery, "recover_all", slow_recovery)
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=3)
    assert step.seen[0].launch.timeout == 600.0  # the full 30 minutes were left


def test_a_hook_that_uses_up_the_deadline_fails_the_row_without_a_run(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    _hook(monkeypatch, lambda tick: setattr(clock, "now", clock.now + 29.5 * 60))
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1, failed=1)
    assert doc["proposals"][0]["state"] == "failed"
    assert doc["proposals"][0]["reason"] == "session_not_started"
    assert step.seen == [] and slots() == 1


@pytest.mark.parametrize(("minutes", "timeout"), [(28, 120.0), (5, 600.0)])
def test_the_run_timeout_is_recomputed_after_the_pre_draft_hook(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    minutes: float,
    timeout: float,
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    _hook(monkeypatch, lambda tick: setattr(clock, "now", clock.now + minutes * 60))
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1)
    assert step.seen[0].launch.timeout == timeout  # min(draft.timeout, time left after the hook)


def test_a_scan_that_lost_its_lease_stops_and_writes_nothing_more(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "beta"))
    inner = Step()

    def steal(prepared: Any) -> None:
        inner(prepared)
        with prepared.db.write() as tx:
            tx.execute("UPDATE leases SET token = 'taken' WHERE object_id = 'scan'")

    monkeypatch.setattr(cmd_propose, "model_step", steal)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert counts(doc) == expect(retros=1, drafted=1, deferred=1)
    assert len(rows()) == 1 and scanned() == [(RETRO, 0, 1, 0)]  # not completed, not fenced-in
    assert lease_ids() == ["scan"]  # the new holder's row survives our release


class Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(gateway, "monotonic", c)
    return c


def test_the_deadline_bounds_the_run_timeout_and_no_run_starts_under_a_minute(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
) -> None:
    config(work, max_per_run=10)
    set_candidates(
        fake,
        candidate("c1", "alpha"),
        candidate("c2", "beta"),
        candidate("c3", "gamma"),
    )
    inner = Step()
    timeouts: list[float] = []
    advances = iter([25 * 60, 4 * 60 + 30])
    started = clock.now

    def timed(prepared: Any) -> None:
        timeouts.append(prepared.launch.timeout)
        left = started + 30 * 60 - clock.now  # the scan deadline is 30 minutes after the start
        assert prepared.launch.timeout <= left and left >= 60
        clock.now += next(advances)
        inner(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", timed)
    code, doc, _ = run(capsys)
    # c1 starts with 30m left (timeout = draft.timeout, 10m); c2 with 5m left (timeout 5m);
    # c3 would start with 30 s left: no run, the retro stays incomplete.
    assert timeouts == [600.0, 300.0]
    assert code == 0 and counts(doc) == expect(retros=1, drafted=2, deferred=1)
    assert scanned() == [(RETRO, 0, 2, 0)] and len(rows()) == 2


def test_an_expired_deadline_stops_before_the_next_retro(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    retro_rows(fake, NEW, OLD)
    inner = Step()

    def slow(prepared: Any) -> None:
        clock.now += 31 * 60
        inner(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", slow)
    code, doc, _ = run(capsys)
    assert code == 0 and counts(doc) == expect(retros=1, drafted=1, deferred=1)
    assert shows(fake) == 1


def test_a_scan_lease_lost_before_the_first_candidate_runs_stores_nothing(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = scan.Scan._has_proposal

    def has(self: Any, retro_id: str, candidate_id: str) -> bool:
        _steal_scan_lease()
        return real(self, retro_id, candidate_id)

    monkeypatch.setattr(scan.Scan, "_has_proposal", has)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert rows() == [] and slots() == 0 and step.seen == [] and plan_checks(fake) == 0


@pytest.mark.parametrize("failure", ["not_found", "session_audit_error"])
def test_a_lost_lease_fences_the_bookkeeping_write_of_a_failed_show(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from self_improve.errors import CliError

    def show(retro_id: str) -> Any:
        _steal_scan_lease()  # taken over while ``retro show`` ran
        if failure == "not_found":
            raise CliError("not_found", retro_id=retro_id)
        raise CliError("failed.session_audit_error")

    monkeypatch.setattr(retro, "show_done", show)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert scanned() == []  # neither the completion nor the failure count was written


def test_admission_stops_a_retro_at_its_cap_before_any_plan_check(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    with store.open_store() as db, db.write() as tx:
        tx.execute(
            "INSERT INTO scanned_retros (retro_id, complete, slots, failures, scanned_at) "
            "VALUES (?, 0, 5, 0, '2026-01-01T00:00:00Z')",
            (RETRO,),
        )
    code, doc, _ = run(capsys)  # max_per_retro is 5: all three are capped, the retro completes
    assert code == 22 and rows() == [] and plan_checks(fake) == 0 and step.seen == []
    assert scanned() == [(RETRO, 1, 5, 0)]


def test_admission_stops_at_the_scan_day_limit_before_any_plan_check(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, max_per_day=2)
    set_candidates(fake, candidate("c1", "alpha"))
    seed_slots(2, "scan")
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and plan_checks(fake) == 0 and step.seen == []


def test_the_store_refuses_a_slot_at_exactly_each_limit() -> None:
    from self_improve.errors import CliError

    with store.open_store() as db:
        for _ in range(2):
            with db.write() as tx:
                proposals.reserve_slot(tx, proposals.SlotPolicy("scan", 3, 2))
        with pytest.raises(CliError) as scan_day, db.write() as tx:
            proposals.reserve_slot(tx, proposals.SlotPolicy("scan", 3, 2))  # 2 of 2 scan slots
        assert scan_day.value.details["reason"] == "daily_limit"
        with db.write() as tx:
            proposals.reserve_slot(tx, proposals.SlotPolicy("manual", 3))  # the third of 3
        with pytest.raises(CliError) as total, db.write() as tx:
            proposals.reserve_slot(tx, proposals.SlotPolicy("manual", 3))  # 3 of 3
        assert total.value.details["reason"] == "daily_limit"


def test_a_filtered_tier_never_opens_the_explicit_context(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    real = cmd_propose.prepare.checked_target

    def raised(ctx: Any, opener: Any, screen: Any) -> Any:
        return dataclasses.replace(real(ctx, opener, screen), tier="sensitive")

    def never(self: Any) -> Any:
        raise AssertionError("the filter comes before the explicit context")

    monkeypatch.setattr(cmd_propose.prepare, "checked_target", raised)
    monkeypatch.setattr(cmd_propose._Explicit, "files", never)
    code, doc, _ = run(capsys)
    assert code == 22 and rows() == [] and slots() == 0 and step.seen == []


@pytest.mark.parametrize(
    ("advance", "timeouts", "drafted"),
    [(29 * 60, [600.0, 60.0], 2), (29 * 60 + 30, [600.0], 1)],
)
def test_exactly_one_minute_left_still_runs_and_less_does_not(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    advance: float,
    timeouts: list[float],
    drafted: int,
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "beta"))
    inner = Step()
    seen: list[float] = []

    def timed(prepared: Any) -> None:
        seen.append(prepared.launch.timeout)
        if len(seen) == 1:
            clock.now += advance
        inner(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", timed)
    code, doc, _ = run(capsys)
    assert code == 0 and seen == timeouts and counts(doc)["drafted"] == drafted


# --- dry run ------------------------------------------------------------------------------------


def test_dry_run_prints_the_counts_and_stores_nothing(
    fake: FakeScript,
    step: Step,
    three: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*a: Any, **k: Any) -> Any:
        raise AssertionError("recovery must not run under --dry-run")

    monkeypatch.setattr(recovery, "recover_all", never)
    code, doc, _ = run(capsys, "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["proposals"] == []
    assert counts(doc) == expect(retros=1, drafted=3)
    assert step.seen == [] and not gateway.state_dir().exists()
    assert not [c for c in fake.calls("claude-session") if c["step"] in ("start", "exec")]


def test_dry_run_honours_budgets_and_existing_state(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work, max_per_run=2)
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "gamma")
    )
    code, doc, _ = run(capsys, "--dry-run")
    assert counts(doc) == expect(retros=1, drafted=2, deferred=1)
    assert run(capsys)[0] == 0  # a real call drafts the same two
    code, doc, _ = run(capsys, "--dry-run")
    assert counts(doc) == expect(retros=1, drafted=1, skipped=2)
    assert slots() == 2 and scanned() == [(RETRO, 0, 2, 0)]


def test_dry_run_with_nothing_to_do_is_exit_0(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config(work)
    code, doc, _ = run(capsys, "--dry-run")
    assert code == 0 and doc["dry_run"] is True


def test_a_dry_run_hard_failure_still_exits_12(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.fail("session-audit", "retro_list", code=1)
    code, doc, _ = run(capsys, "--dry-run")
    assert code == 12 and doc["error"]["details"]["reason"] == "session_audit_error"


# --- the log ------------------------------------------------------------------------------------


def test_a_scan_summary_is_logged_only_when_a_count_is_non_zero(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    def scan_records() -> list[dict[str, Any]]:
        found = []
        for path in gateway.state_dir().rglob("*.jsonl"):
            for line in path.read_text().splitlines():
                record = json.loads(line)
                if "retros" in record and "drafted" in record:
                    found.append(record)
        return found

    assert run(capsys)[0] == 0
    (record,) = scan_records()
    assert record["drafted"] == 3 and record["retros"] == 1
    assert run(capsys)[0] == 22  # retro complete: nothing is read, nothing is logged
    assert len(scan_records()) == 1


# --- boundaries ---------------------------------------------------------------------------------


def _walk(node: ast.AST) -> Any:
    """``ast.walk`` without the ``if TYPE_CHECKING:`` blocks (they import nothing at run time)."""
    yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.dump(child.test):
            continue
        yield from _walk(child)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in _walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                for alias in node.names:
                    names.add(f"{base}.{alias.name}".strip(".") if not base else base)
                    names.add(alias.name)
                if base:
                    names.add(base)
            else:
                names.add(base)
        elif isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
    return names


def _closure(start: Path) -> set[str]:
    """The module files under ``src/self_improve`` reachable from ``start`` by imports."""
    seen: set[str] = set()
    todo = [start]
    while todo:
        path = todo.pop()
        for name in _imports(path):
            leaf = name.split(".")[-1]
            for candidate_path in (SRC / f"{leaf}.py", SRC / "commands" / f"{leaf}.py"):
                if candidate_path.exists() and candidate_path.name not in seen:
                    seen.add(candidate_path.name)
                    todo.append(candidate_path)
    return seen


def test_scan_never_reaches_the_accept_code_or_a_prompt() -> None:
    reached = _closure(SRC / "commands" / "cmd_scan.py")
    assert "scan.py" in reached
    for forbidden in (
        "applyflow.py", "confirm.py", "cmd_accept.py", "cmd_undo.py", "cmd_edit.py",
    ):  # fmt: skip
        # (apply.py is reached through recovery: it settles crashed applies and fires no hook)
        assert forbidden not in reached, forbidden
    for name in ("scan.py", "cmd_scan.py"):
        text = (SRC / name if name == "scan.py" else SRC / "commands" / name).read_text()
        assert "stdin" not in text and "input(" not in text and "tty" not in text.lower()


def test_scan_opens_no_subprocess_clock_or_home_by_itself() -> None:
    for name in ("scan.py", "commands/cmd_scan.py"):
        text = (SRC / name).read_text()
        for banned in ("subprocess", "time.time", "time.monotonic", "datetime.now", "expanduser"):
            assert banned not in text, (name, banned)


# --- nothing else reads the retro ---------------------------------------------------------------


def test_commands_on_a_scanned_row_never_call_session_audit(
    fake: FakeScript, step: Step, three: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys)[0] == 0
    before = len(fake.calls("session-audit"))
    with store.open_store() as db:
        pid = db.conn.execute("SELECT id FROM proposals ORDER BY candidate_id").fetchone()[0]
    for argv in (["show", pid], ["list"], ["reject", pid]):
        assert main([*argv, "--json"]) == 0
    assert len(fake.calls("session-audit")) == before


_SPEC = [{"cmd": "x", "timeout": 1.0}]


# --- R4: the scan lease while a post-attention hook runs -------------------------------------


def scan_with_attention_hooks(
    fake: Any, work: Path, monkeypatch: pytest.MonkeyPatch, specs: int = 1
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"))
    real = hooks.configured
    monkeypatch.setattr(
        hooks,
        "configured",
        lambda cfg, name: list(_SPEC) * specs if name == "post-attention" else real(cfg, name),
    )
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))


def test_a_post_attention_hook_longer_than_the_renew_interval_renews_the_scan_lease(
    fake: Any, work: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    scan_with_attention_hooks(fake, work, monkeypatch)
    stamps: list[str | None] = []

    def long_hook(*_a: Any, tick: Any = None, **_k: Any) -> None:
        assert tick is not None  # scan's heartbeat reaches the post hook
        stamps.append(_expires("scan"))
        time.sleep(1.1)
        tick()  # what the runner does every RENEW_SECONDS
        stamps.append(_expires("scan"))

    monkeypatch.setattr(hooks, "_run_one", long_hook)
    assert run(capsys)[0] == 0
    assert len(stamps) == 2 and stamps[0] is not None and stamps[1] > stamps[0]  # type: ignore[operator]


def test_a_scan_lease_lost_during_a_post_attention_hook_runs_no_later_hook(
    fake: Any, work: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    scan_with_attention_hooks(fake, work, monkeypatch, specs=2)
    calls: list[int] = []

    def steal(*_a: Any, tick: Any = None, **_k: Any) -> None:
        calls.append(1)
        _steal_scan_lease()
        tick()  # raises LeaseLost: the hook's process group is ended

    monkeypatch.setattr(hooks, "_run_one", steal)
    code, doc, _ = run(capsys)
    assert code == 0 and doc["warnings"] == ["already_running"]
    assert calls == [1]


def test_a_signal_during_a_post_attention_hook_stops_the_scan_before_the_next_candidate(
    fake: Any, work: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config(work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "beta"))
    real = hooks.configured
    monkeypatch.setattr(
        hooks,
        "configured",
        lambda cfg, name: list(_SPEC) if name == "post-attention" else real(cfg, name),
    )
    step = Step(ready=("c1", "c2"))
    monkeypatch.setattr(cmd_propose, "model_step", step)
    calls: list[int] = []

    def signalled(*_a: Any, **_k: Any) -> None:
        calls.append(1)
        raise sigexit.SignalExit(143)

    monkeypatch.setattr(hooks, "_run_one", signalled)
    code = main(["scan", "--json"])
    capsys.readouterr()
    assert code == 143  # the signal's code, not the stored result's 0
    assert calls == [1]  # no second hook
    with store.open_store() as db:
        states = db.conn.execute("SELECT state FROM proposals").fetchall()
        assert db.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 0
    assert states == [("ready",)]  # candidate 1 keeps its stored result; candidate 2 never started
