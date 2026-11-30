# ruff: noqa: F811, F401
"""``propose`` and the ``pre-draft`` hook: step 11 of the order of checks, through the CLI."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, hooks, leases, proposals, session, store
from self_improve.cli import main
from self_improve.commands import cmd_propose

from . import schemacheck
from .fakes import FakeScript
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    Step,
    candidate,
    cli,
    fake,
    modes,
    rows,
    set_candidates,
    skill,
    slots,
    step,
    valid,
    work,
    write_config,
)

pytestmark = pytest.mark.usefixtures("fake_shell")


def hook_config(cmd: str, *more: str, timeout: float | None = None) -> None:
    items = "".join(
        f"    - cmd: {json.dumps(c)}\n" + (f"      timeout: {timeout}\n" if timeout else "")
        for c in (cmd, *more)
    )
    write_config(Path(os.environ["HOME"]), f"hooks:\n  pre-draft:\n{items}")


def lease_count() -> int:
    with store.open_store() as db:
        return db.conn.execute("SELECT count(*) FROM leases").fetchone()[0]


def propose(
    capsys: pytest.CaptureFixture[str], work: Path, *extra: str
) -> tuple[int, Any, str, Path]:
    path = skill(work)
    code, doc, err = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), *extra)
    return code, doc, err, path


def test_a_continuing_hook_gets_the_payload_after_the_row_and_lease_exist(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = work / "payload.json"
    hook_config(f"stdin {stdin}")
    seen: dict[str, Any] = {}
    real = hooks.run_pre

    def spy(specs: Any, **kw: Any) -> Any:
        with store.open_store() as db:
            seen["row"] = db.conn.execute(
                "SELECT id, state FROM proposals WHERE id = ?", (kw["object_id"],)
            ).fetchone()
            seen["lease"] = leases.is_live(db, kw["object_id"])
        seen["steps_so_far"] = len(step.seen)
        return real(specs, **kw)

    monkeypatch.setattr(hooks, "run_pre", spy)
    code, doc, _, _ = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "no_change"
    pid = doc["proposals"][0]["id"]
    assert tuple(seen["row"]) == (pid, "drafting") and seen["lease"] is True
    assert seen["steps_so_far"] == 0 and len(step.seen) == 1  # before the model step
    payload = json.loads(stdin.read_text())
    assert schemacheck.errors(payload, "hooks/pre-draft.json") == []
    assert payload["object_id"] == pid and payload["hook"] == "pre-draft"
    assert (payload["retro_id"], payload["candidate_id"], payload["revision"]) == (RETRO, "c1", 1)
    assert (payload["target_class"], payload["risk"], payload["tier"]) == (
        "skill", "medium", "ordinary",
    )  # fmt: skip
    assert payload["model"] is None
    assert payload["labels"][:2] == [f"retro={RETRO}", "candidate=c1"]
    assert "Synthetic proposal text." not in json.dumps(payload)


def test_the_payload_carries_the_model_of_the_launch(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stdin = work / "payload.json"
    hook_config(f"stdin {stdin}")
    code, _, _, _ = propose(capsys, work, "--model", "haiku-x")
    assert code == 0
    assert json.loads(stdin.read_text())["model"] == "haiku-x"


@pytest.mark.parametrize(
    ("cmd", "code", "reason", "envelope"),
    [
        ("exit 1", 11, "hook_vetoed", "vetoed"),
        ("exit 127", 11, "hook_vetoed", "vetoed"),
        ("kill KILL", 11, "hook_vetoed", "vetoed"),
        ("exit 13", 13, "hook_escalated", "needs_human"),
    ],
)
def test_a_veto_or_escalation_stores_failed_keeps_the_slot_and_runs_no_model(
    fake: FakeScript,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    cmd: str,
    code: int,
    reason: str,
    envelope: str,
) -> None:
    hook_config(cmd)
    got, doc, _, _ = propose(capsys, work)
    assert got == code
    assert doc["error"]["code"] == envelope and doc["error"]["details"]["reason"] == reason
    assert doc["proposals"][0]["state"] == "failed" and doc["proposals"][0]["reason"] == reason
    assert rows("state, reason, finished_at IS NOT NULL") == [("failed", reason, 1)]
    assert slots() == 1 and lease_count() == 0
    assert step.seen == []
    assert [c["step"] for c in fake.calls("claude-session")].count("start") == 0
    valid(doc)


def test_a_timed_out_hook_vetoes(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook_config("sleep 30", timeout=0.5)
    code, doc, _, _ = propose(capsys, work)
    assert code == 11 and doc["proposals"][0]["reason"] == "hook_vetoed" and step.seen == []


def test_again_retries_a_vetoed_draft_and_supersedes_it_on_ready(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = skill(work)
    hook_config("exit 1")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 11
    first = doc["proposals"][0]["id"]
    # without --again the failed row is returned (no model run, no hook)
    code, again, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 0 and again["proposals"][0]["id"] == first
    hook_config("exit 0")
    s = Step(ready=("c1",))
    monkeypatch.setattr(cmd_propose, "model_step", s)
    code, retried, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--again")
    assert code == 0 and retried["proposals"][0]["state"] == "ready"
    new = retried["proposals"][0]["id"]
    got = {r[0]: (r[1], r[2]) for r in rows("id, state, reason")}
    assert got == {first: ("rejected", "superseded"), new: ("ready", None)}
    assert slots() == 2


def test_a_veto_with_the_daily_limit_spent_still_counts_its_slot(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1")
    path = skill(work)
    hook_config("exit 1")
    assert cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))[0] == 11
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--again")
    assert code == 20 and doc["error"]["details"]["reason"] == "daily_limit"
    assert len(rows()) == 1 and slots() == 1


def test_the_decision_ids_of_the_hook_reach_the_log_of_the_failed_row(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook_config('out \'{"decision_id": ["dec-7", "dec-8"]}\'; exit 1')
    code, doc, _, _ = propose(capsys, work)
    assert code == 11
    log = (gateway.state_dir() / "log.jsonl").read_text().splitlines()
    failed = [json.loads(line) for line in log if '"failed"' in line]
    assert failed and failed[-1]["decision_ids"] == ["dec-7", "dec-8"]


def test_cli_decision_ids_and_hook_decision_ids_are_both_logged_without_repeats(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook_config('out \'{"decision_id": ["dec-7", "cli-1"]}\'; exit 1')
    path = skill(work)
    code, _, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(path), "--decision-id", "cli-1"
    )
    assert code == 11
    log = [
        json.loads(line) for line in (gateway.state_dir() / "log.jsonl").read_text().splitlines()
    ]
    assert [r["decision_ids"] for r in log if r.get("state") == "failed"] == [["cli-1", "dec-7"]]


def test_over_64_kib_of_hook_output_is_cut_with_a_warning_on_stderr(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook_config(f"blast {hooks.STDOUT_CAP * 4}")
    code, doc, err, _ = propose(capsys, work)
    assert code == 0 and "hook_output_cut" in err
    assert "xxxx" not in err and "xxxx" not in json.dumps(doc)


def test_nothing_a_hostile_hook_prints_is_echoed(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook_config("out 'HOSTILE-OUT'; err 'HOSTILE-ERR'; exit 1")
    code, doc, err, _ = propose(capsys, work)
    text = json.dumps(doc) + err + capsys.readouterr().out
    assert code == 11 and "HOSTILE" not in text


def test_hooks_run_once_per_drafting_candidate_and_never_for_the_others(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = work / "ran"
    a, b = skill(work, "a"), skill(work, "b")
    write_config(
        Path(os.environ["HOME"]),
        f"""
        targets:
          - {{path: "{a}", class: skill, name: alpha}}
          - {{path: "{b}", class: skill, name: beta}}
        hooks:
          pre-draft:
            - cmd: "count {log}"
        """,
    )
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "nothing")
    )
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 0
    assert log.read_text().count("x") == 2  # c3 is unresolved: no model, no hook
    code, _, _ = cli(capsys, RETRO, "--all")  # existing rows are returned
    assert log.read_text().count("x") == 2


def test_dry_run_runs_no_hook(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = work / "ran"
    hook_config(f"count {log}")
    code, _, _, _ = propose(capsys, work, "--dry-run")
    assert code == 0 and not log.exists()


def test_the_lease_is_renewed_while_a_slow_hook_runs(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 1)
    renewed: list[bool] = []
    real = leases.renew

    def counting(db: Any, lease: Any) -> Any:
        renewed.append(True)
        return real(db, lease)

    monkeypatch.setattr(leases, "renew", counting)
    hook_config("sleep 2.6")
    code, _, _, _ = propose(capsys, work)
    assert code == 0 and len(renewed) >= 1


def test_a_lease_taken_over_during_the_hook_stops_it_and_runs_no_model(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(leases, "RENEW_SECONDS", 1)
    real = leases.renew

    def taken_over(db: Any, lease: Any) -> Any:
        # another holder really takes the lease: its token replaces ours in the store
        with db.write() as tx:
            tx.execute(
                "UPDATE leases SET token = ?, holder_pid = ? WHERE object_id = ?",
                ("other-holder-token", 1, lease.object_id),
            )
        return real(db, lease)  # the real renew finds the token changed and returns None

    monkeypatch.setattr(leases, "renew", taken_over)
    hook_config("sleep 30", timeout=60)
    started = time.monotonic()
    code, doc, _, _ = propose(capsys, work)
    assert time.monotonic() - started < 20
    assert code == 20 and step.seen == []  # already_running: the new holder settles the row
    assert doc["error"]["details"]["reason"] == "already_running"
    # the fence: this process neither writes the row (no `failed`) nor releases the new lease
    assert rows("state, reason") == [("drafting", None)]
    with store.open_store() as db:
        tokens = [r[0] for r in db.conn.execute("SELECT token FROM leases")]
    assert tokens == ["other-holder-token"]


def test_a_signal_during_the_hook_fails_the_row_as_interrupted(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from self_improve import sigexit

    def interrupted(*_a: Any, **_k: Any) -> Any:
        raise sigexit.SignalExit(143)

    monkeypatch.setattr(hooks, "run_pre", interrupted)
    hook_config("exit 0")
    path = skill(work)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path), "--json"]) == 143
    assert rows("state, reason") == [("failed", "interrupted")]
    assert lease_count() == 0 and step.seen == []


def test_a_bug_in_the_hook_runner_fails_the_row_and_runs_no_model(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(hooks, "run_pre", lambda *a, **k: 1 / 0)
    hook_config("exit 0")
    code, doc, _, _ = propose(capsys, work)
    assert code == 1 and doc["error"]["code"] == "internal"
    assert rows("state, reason") == [("failed", "session_not_started")]
    assert step.seen == [] and lease_count() == 0
