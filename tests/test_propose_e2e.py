# ruff: noqa: F811, F401
"""``propose`` from the retro to a stored result with no stand-in step: the real hand-off, the
real session layer and the real artifact validation, against the fake claude-session and
session-audit. A hook, the daily limit, ``--again`` promotion and the attention hook-point are
checked on the same path."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, hooks, leases, proposals, recovery, store
from self_improve.cli import main

from .fakes import FakeScript
from .test_artifact import GOOD_PAIRS, MARKER, TEXT, sha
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
    valid,
    work,
    write_config,
)
from .test_session import (  # noqa: F401  (fixtures)
    EXEC_ROWS,
    ID,
    Spy,
    lease_count,
    spy,
    steps,
)


def writes_artifact(
    fake: FakeScript, spy: Spy, directory: Path, **change: Any
) -> Callable[[], None]:
    """Make the run's ``exec`` leave the artifact of the staged request (plus ``change``)."""

    def write() -> None:
        base = Path(os.environ["XDG_STATE_HOME"]) / "self-improve" / "inputs"
        request = sorted(base.glob("*/1/request.json"))[-1]
        req = json.loads(request.read_bytes())
        doc = {
            "proposal_id": req["proposal_id"],
            "run_token": req["run_token"],
            "target_sha256": req["target_sha256"],
            "marker": MARKER,
            "outcome": "edit",
            "rationale": "Clearer.",
            "replacements": GOOD_PAIRS,
        }
        doc.update(change)
        data = json.dumps(doc).encode()
        file = directory / f"proposal-{req['proposal_id']}.json"
        file.write_bytes(data)
        frozen = {
            "name": "proposal.json",
            "path": str(file),
            "sha256": sha(data),
            "size": len(data),
        }
        report = {"report": {"artifact": frozen}}
        fake.script("claude-session", "status", {"doc": {"run": report}})
        fake.script("claude-session", "exec", {"outcome": "done", "doc": report})

    spy.before["exec"] = write
    return write


@pytest.fixture
def frozen(tmp_path: Path) -> Path:
    path = tmp_path / "frozen"
    path.mkdir()
    return path


def run_propose(
    capsys: pytest.CaptureFixture[str], work: Path, *extra: str, text: str = TEXT
) -> tuple[int, Any, Path]:
    path = skill(work, text=text)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), *extra)
    return code, doc, path


def test_retro_to_ready(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    writes_artifact(fake, spy, frozen)
    code, doc, _ = run_propose(capsys, work)
    assert code == 0 and doc["error"] is None
    (p,) = doc["proposals"]
    assert p["state"] == "ready" and p["outcome"] == "edit" and p["replacements"] == GOOD_PAIRS
    assert p["csession_id"] == ID and p["plan_sha256"] and p["post_sha256"]
    valid(doc)
    assert lease_count() == 0 and slots() == 1
    assert "forget" not in steps(fake)  # a ready proposal keeps its session for edits


def test_retro_to_no_change(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    writes_artifact(fake, spy, frozen, outcome="no_change", replacements=[], rationale="Fine.")
    code, doc, _ = run_propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "no_change"
    assert doc["proposals"][0]["rationale"] == "Fine."
    valid(doc)
    assert lease_count() == 0 and "forget" not in steps(fake)


@pytest.mark.parametrize("token", list(EXEC_ROWS))
def test_retro_to_each_session_failure(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str], token: str
) -> None:
    exit_code, code, reason, stored, _ = EXEC_ROWS[token]
    fake.outcome("exec", token)
    status, doc, _ = run_propose(capsys, work)
    assert status == exit_code and doc["error"]["details"]["reason"] == reason
    assert rows("state, reason") == [("failed", stored)]
    assert lease_count() == 0 and slots() == 1
    valid(doc)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"marker": "not the marker"}, "marker_mismatch"),
        ({"run_token": "x" * 24}, "identity_mismatch"),
        ({"rationale": ""}, "artifact_invalid"),
        ({"replacements": [{"old": "absent text", "new": "x"}]}, "invalid_edit"),
    ],
)
def test_retro_to_each_artifact_failure(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
    reason: str,
) -> None:
    writes_artifact(fake, spy, frozen, **change)
    code, doc, _ = run_propose(capsys, work)
    assert code == 12 and doc["error"]["details"]["reason"] == reason
    assert rows("state, reason") == [("failed", reason)]
    assert lease_count() == 0
    assert steps(fake)[-1] == "forget"  # a failed draft's session is forgotten


def test_a_target_changed_during_the_run_is_stale(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    write = writes_artifact(fake, spy, frozen)

    def change_then_write() -> None:
        write()
        path.write_text("# Demo\nChanged underneath.\n")

    spy.before["exec"] = change_then_write
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 20 and doc["error"]["details"]["reason"] == "stale"
    assert rows("state") == [("stale",)]


def test_the_hook_runs_before_the_session_starts_and_the_row_is_ready_after(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    fake_shell: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ran = work / "hook-ran"
    write_config(Path(os.environ["HOME"]), f'hooks:\n  pre-draft:\n    - cmd: "count {ran}"\n')
    writes_artifact(fake, spy, frozen)
    seen: list[bool] = []
    spy.before["start"] = lambda: seen.append(ran.exists())
    code, doc, _ = run_propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    assert seen == [True]  # the hook finished before `claude-session start`


def test_a_vetoed_hook_starts_no_session(
    fake: FakeScript, spy: Spy, work: Path, fake_shell: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(Path(os.environ["HOME"]), 'hooks:\n  pre-draft:\n    - cmd: "exit 3"\n')
    code, doc, _ = run_propose(capsys, work)
    assert code == 11
    assert [s for s in steps(fake) if s not in ("version", "start_dry_run")] == []
    assert rows("state, reason") == [("failed", "hook_vetoed")] and lease_count() == 0


# --- --again promotion -------------------------------------------------------------------------


def test_again_reaching_ready_supersedes_the_older_rows(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    fake.outcome("exec", "failed")
    code, first, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 18
    old = first["proposals"][0]["id"]
    writes_artifact(fake, spy, frozen)
    code, second, _ = cli(capsys, RETRO, "--candidate", "c1", "--again")
    assert code == 0 and second["proposals"][0]["state"] == "ready"
    new = second["proposals"][0]["id"]
    assert {r[0]: (r[1], r[2]) for r in rows("id, state, reason")} == {
        old: ("rejected", "superseded"),
        new: ("ready", None),
    }
    assert slots() == 2


def test_again_that_ends_failed_or_no_change_supersedes_nothing(
    fake: FakeScript, spy: Spy, work: Path, frozen: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    writes_artifact(fake, spy, frozen)
    code, first, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 0 and first["proposals"][0]["state"] == "ready"
    writes_artifact(fake, spy, frozen, outcome="no_change", replacements=[], rationale="Fine.")
    code, second, _ = cli(capsys, RETRO, "--candidate", "c1", "--again")
    assert code == 0 and second["proposals"][0]["state"] == "no_change"
    assert sorted(r[0] for r in rows("state")) == ["no_change", "ready"]


# --- the attention hook-point ----------------------------------------------------------------


@pytest.fixture
def attention(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    fired: list[tuple[str, str]] = []
    monkeypatch.setattr(
        hooks,
        "fire_post_attention",
        lambda cfg, row, reason, tick=None: fired.append((row.state, reason)),
    )
    return fired


def test_attention_fires_for_ready_and_for_failed_only(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    attention: list[tuple[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    writes_artifact(fake, spy, frozen)
    assert run_propose(capsys, work)[0] == 0
    assert attention == [("ready", "proposal_ready")]
    attention.clear()
    spy.before.pop("exec")  # no more artifacts: the next run fails
    fake.outcome("exec", "failed")
    assert cli(capsys, RETRO, "--candidate", "c1", "--again")[0] == 18
    assert attention == [("failed", "draft_failed")]
    attention.clear()
    writes_artifact(fake, spy, frozen, outcome="no_change", replacements=[], rationale="Fine.")
    assert cli(capsys, RETRO, "--candidate", "c1", "--again")[0] == 0
    assert attention == []  # no_change is not an attention state
    assert cli(capsys, RETRO, "--candidate", "c1")[0] == 0  # an existing row
    assert attention == []


def test_attention_fires_for_a_hook_veto(
    fake: FakeScript,
    work: Path,
    fake_shell: Path,
    attention: list[tuple[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(Path(os.environ["HOME"]), 'hooks:\n  pre-draft:\n    - cmd: "exit 1"\n')
    assert run_propose(capsys, work)[0] == 11
    assert attention == [("failed", "draft_failed")]


def test_a_failing_attention_hook_never_changes_the_result(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(*_a: Any) -> None:
        raise RuntimeError("hook bug")

    monkeypatch.setattr(hooks, "fire_post_attention", boom)
    writes_artifact(fake, spy, frozen)
    code, doc, _ = run_propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"


# --- the daily limit ---------------------------------------------------------------------------


def test_the_limit_is_a_utc_day_and_a_new_day_has_room_again(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import UTC, datetime, timedelta

    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1")
    start = datetime(2026, 3, 1, 23, 59, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(gateway, "now", lambda: clock["now"])
    path = skill(work)
    fake.outcome("exec", "failed")
    assert cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))[0] == 18
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--again")
    assert code == 20 and doc["error"]["details"]["reason"] == "daily_limit"
    assert len(rows()) == 1 and slots() == 1
    clock["now"] = start + timedelta(minutes=2)  # past midnight UTC
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--again")
    assert code == 18  # drafted (and failed again): the new day has a slot
    assert len(rows()) == 2 and slots() == 2


CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from self_improve import gateway
    gateway.home_dir = lambda: sys.argv[1]
    gateway.user_name = lambda: "tester"
    from self_improve.commands import cmd_propose
    cmd_propose.model_step = lambda prepared: None  # the row stays drafting
    from self_improve.cli import main
    print("ready", flush=True)
    deadline = time.monotonic() + 60
    while not Path(sys.argv[2]).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    print(main(["propose", "ra-abcdefgh", "--candidate", sys.argv[3], "--target", sys.argv[4],
                "--json"]), flush=True)
    """
)


@pytest.mark.process
def test_racing_processes_never_spend_more_slots_than_the_limit(
    fake: FakeScript,
    isolated_environment: Path,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three processes, three candidates, a limit of two: exactly two rows and two slots."""
    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "2")
    set_candidates(fake, candidate("c1"), candidate("c2"), candidate("c3"))
    paths = [skill(work, f"s{i}") for i in range(3)]
    store.open_store().close()
    go = tmp_path / "go"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, str(isolated_environment), str(go), f"c{i + 1}", str(p)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )  # fmt: skip
        for i, p in enumerate(paths)
    ]
    codes: list[int] = []
    try:
        for p in procs:
            assert p.stdout is not None and p.stdout.readline().strip() == "ready"
        go.write_text("go")
        for p in procs:
            rest, _ = p.communicate(timeout=120)
            codes.append(int(rest.strip().splitlines()[-1]))
    finally:
        for p in procs:
            if p.poll() is None:
                p.wait(timeout=60)  # our own children, by handle
    assert sorted(codes) == [0, 0, 20]
    assert len(rows()) == 2 and slots() == 2
