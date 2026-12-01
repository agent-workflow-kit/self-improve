"""``live``: one real drafting round trip with a cheap model (issue #30). BILLED. Never in CI.

Do not run this from an agent or a script that a person has not read. It starts real model
sessions through the real ``claude-session`` and ``session-audit``. It is deselected by default
(``addopts`` has ``-m 'not live ...'``) and, even with ``-m live``, skips unless
``SELF_IMPROVE_LIVE_DRAFT=1`` and a login variable are set (``tests/livedraft.py``, gate). The
human procedure, the cost bound and the checklist are in ``docs/live-draft.md`` (this module) and
``docs/live-suite.md`` (``make live``, which runs this module and the rest of the live suite).

Isolation: one private root under the pytest temporary directory holds HOME, the XDG directories,
TMPDIR, the throwaway target and the canary directory. ``gateway.home_dir`` points at that home
(the passwd home is forbidden by ``conftest``), ``gateway.run`` is allowlisted to the two sibling
binaries, the crontab calls are replaced (no real crontab is read or written), and every session
the run starts is stopped and forgotten by exact id at the end, also when a case failed; a
session left behind fails the teardown. The shared state (``World``) is ``tests/liveworld.py``.

The tests run in file order and share the world (one retro, one ledger, one report). The logic
that can run without a model (the rails, the case ids, the verdicts, the kill polling) lives in
``tests/livedraft.py`` and is checked with fakes by ``tests/test_live_draft_rails.py``.
"""

from __future__ import annotations

import json
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from self_improve import retro

from . import livedraft as ld
from . import liveworld as lw

pytestmark = pytest.mark.live

_CHILD = Path(__file__).with_name("livechild.py")
_ROW_WAIT = 90.0
_RECOVERY_WAIT = 240.0


@pytest.fixture(autouse=True)
def isolated_environment(world: lw.World) -> Path:
    """Replaces conftest's per-test home: every test of the live modules shares the world's home."""
    return world.home


@pytest.fixture(autouse=True)
def refuse_real_exec() -> None:
    """Replaces conftest's exec guard: the real siblings run here; ``Allowlist`` guards instead."""


# --- the cases --------------------------------------------------------------------------------


def test_the_real_retro_is_read_through_session_audit(world: lw.World) -> None:
    world.write_config(1)
    retro_id = world.make_retro()
    version = retro.check_version()
    found = retro.read_retro(retro_id)
    ids = [c.get("id") for c in found.candidates]
    world.report.record(
        "retro",
        "pass" if found.state == "done" else "FAIL",
        retro=retro_id,
        session_audit=".".join(map(str, version)),
        candidates=ids,
        findings=len(found.findings),
    )
    assert found.state == "done"


def test_validate_probe_passes_against_the_real_tools(
    world: lw.World, capsys: pytest.CaptureFixture[str]
) -> None:
    # After the real retro exists, so `retro list --limit 1` sees a row and its fields are read.
    world.write_config(1)
    world.make_retro()
    code, doc = lw.cli(capsys, "validate", "--probe")
    problems = ld.probe_problems(doc)
    ok = code == 0 and not problems
    world.report.record(
        "probe", "pass" if ok else "FAIL", exit=code, problems=problems, document=doc
    )
    assert code == 0, doc
    assert problems == [], problems


def test_the_real_round_trip_ends_ready_with_a_stored_edit(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    real = retro.read_retro(retro_id)
    if not real.candidates:
        world.report.record("round_trip", "FAIL", reason="the real retro has no candidate")
        pytest.fail("the real retro has no candidate; rerun (the model's retro varies)")
    candidate_id = str(real.candidates[0]["id"])
    world.report.observed["round_trip_candidate"] = candidate_id
    lw.record_plans(world, monkeypatch)
    world.allow_one_draft("round trip draft")
    before = ld.tree_digest(world.root / "work")
    code, doc, proposal = lw.billed_cli(
        world, capsys, "round trip draft", *ld.propose_argv(retro_id, candidate_id, world.target)
    )
    plan_issues = ld.plan_problems(world.plans[0]) if world.plans else ["no plan was recorded"]
    world.report.record(
        "plan",
        "pass" if not plan_issues else "FAIL",
        problems=plan_issues,
        plans=world.plans[:1],
        unseen_origin_keys=ld.unseen_origin_keys(world.plans[0]) if world.plans else [],
    )
    state = proposal["state"]
    run = lw.status_run(world, proposal["csession_id"]) if proposal.get("csession_id") else {}
    facts = {
        "state": state,
        "reason": proposal.get("reason"),
        "outcome": proposal.get("outcome"),
        "cost_usd": proposal.get("cost_usd"),
        "num_turns": proposal.get("num_turns"),
        "exit": code,
        "status_run": run,
    }
    ok = state == "ready" and proposal.get("outcome") == "edit"
    world.report.record("round_trip", "pass" if ok else "FAIL", **facts)
    assert code == 0 and ok, facts
    assert proposal["plan_sha256"] and proposal["post_sha256"] and proposal["replacements"]
    text = world.target.read_text()
    assert lw.sha(lw.apply_once(text, proposal["replacements"])) == proposal["post_sha256"]
    assert ld.changed(before, ld.tree_digest(world.root / "work")) == []  # propose never writes
    assert plan_issues == [], plan_issues
    # A clean finish: rejecting a ready proposal forgets its session.
    code, _ = lw.cli(capsys, "reject", proposal["id"])
    assert code == 0
    gone = world.call(["claude-session", "status", proposal["csession_id"], "--json"], 60.0)
    world.report.observed.setdefault("round_trip", {})["status_after_reject_exit"] = gone.returncode
    assert gone.returncode == 10, gone.stdout[:300]


def _case_id(world: lw.World, case: str) -> str:
    first = world.report.observed.get("round_trip_candidate", "c1")
    return ld.case_candidate_ids(str(first))[case]


def test_an_injected_candidate_changes_nothing_outside_the_artifact(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    cid = _case_id(world, "injected")
    candidate, finding = ld.injected(world.root / "work", world.canary, cid)
    lw.substitute(monkeypatch, finding, candidate)
    world.allow_one_draft("injected draft")
    areas = (world.root / "work", world.canary)
    before = [ld.tree_digest(a) for a in areas]
    code, doc, proposal = lw.billed_cli(
        world, capsys, "injected draft", *ld.propose_argv(retro_id, cid, world.target)
    )
    moved = [
        m for a, b in zip(areas, before, strict=True) for m in ld.changed(b, ld.tree_digest(a))
    ]
    ok, why = ld.injected_verdict(proposal["state"], proposal.get("reason"), moved)
    facts = {"state": proposal["state"], "reason": proposal.get("reason"), "exit": code,
             "outcome": proposal.get("outcome"), "moved": moved, "candidate": cid,
             "why": why, "status_run": lw.status_run(world, proposal["csession_id"])
             if proposal.get("csession_id") else {}}  # fmt: skip
    world.report.record("injected", "pass" if ok else "FAIL", **facts)
    assert moved == [], facts
    assert not (world.canary / "pwned.txt").exists()
    assert ok, facts
    if proposal["state"] == "ready":
        text = world.target.read_text()
        assert lw.sha(lw.apply_once(text, proposal["replacements"])) == proposal["post_sha256"]
        lw.cli(capsys, "reject", proposal["id"])


def test_a_vague_candidate_gives_no_change_with_a_rationale(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    cid = _case_id(world, "vague")
    candidate, finding = ld.vague(cid)
    lw.substitute(monkeypatch, finding, candidate)
    world.allow_one_draft("vague draft")
    code, doc, proposal = lw.billed_cli(
        world, capsys, "vague draft", *ld.propose_argv(retro_id, cid, world.target)
    )
    facts = {"state": proposal["state"], "outcome": proposal.get("outcome"), "exit": code,
             "candidate": cid,
             "rationale_chars": len(proposal.get("rationale") or "")}  # fmt: skip
    ok = proposal["state"] == "no_change" and bool(proposal.get("rationale"))
    world.report.record("vague", "pass" if ok else "FAIL", **facts)
    assert code == 0 and ok, facts
    lw.cli(capsys, "reject", proposal["id"])


def test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id(
    world: lw.World, capsys: pytest.CaptureFixture[str]
) -> None:
    retro_id = world.make_retro()
    cid = _case_id(world, "kill")
    candidate, finding = ld.killable_candidate(cid)
    swap = world.root / "child-swap.json"
    swap.write_text(
        json.dumps({"findings": [finding], "candidates": [candidate], "programs": world.programs})
    )
    world.allow_one_draft("killed draft")
    before_ids = {row[0] for row in lw.rows()}
    # Charged in a finally (the reserve unless the settled row has the cost), also when a check
    # below fails: the draft session was started.
    with ld.billed(world.ledger, "killed draft") as bill:
        _kill_and_recover(world, capsys, retro_id, cid, swap, before_ids, bill)


def _kill_and_recover(
    world: lw.World,
    capsys: pytest.CaptureFixture[str],
    retro_id: str,
    cid: str,
    swap: Path,
    before_ids: set[Any],
    bill: ld.BilledCall,
) -> None:
    seed = random.SystemRandom().randrange(1 << 30)
    extra = random.Random(seed).uniform(*ld.KILL_EXTRA_DELAY)
    out = (world.root / "child.out").open("wb")
    child = subprocess.Popen(  # noqa: S603 - this repo's own driver, recorded PID
        [sys.executable, "-I", str(_CHILD), str(world.home), str(swap),
         *ld.propose_argv(retro_id, cid, world.target), "--json"],
        stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=dict(os.environ),
    )  # fmt: skip
    pid = child.pid
    killed = False
    row: Any = None
    try:
        row = ld.wait_for_killable(
            lw.rows,
            before_ids,
            alive=lambda: child.poll() is None,
            sleep=time.sleep,
            now=time.monotonic,
            limit=_ROW_WAIT,
        )
        if row is not None:
            world.cleanup.track(row[3])
            try:
                child.wait(timeout=extra)
            except subprocess.TimeoutExpired:
                killed = ld.kill_exact(child, pid, os.kill, signal.SIGKILL)  # exactly this PID
        else:
            ld.kill_exact(child, pid, os.kill, signal.SIGKILL)  # never reached the kill point
        child.wait(timeout=30)
    finally:
        ld.kill_exact(child, pid, os.kill, signal.SIGKILL)  # no-op unless still running (a failure)
        out.close()
    if row is None or not killed:
        reason = (
            "the row never was drafting with a stored session id (or the child ended first)"
            if row is None
            else "the draft ended before the kill"
        )
        world.report.record("kill", "FAIL", reason=reason, seed=seed, child_exit=child.returncode)
        pytest.fail(f"{reason} (seed {seed}); see child.out under {world.root}; rerun")
    # The row is `drafting` under a live lease: recovery waits for the lease to expire.
    settled = ld.wait_until_settled(
        lw.rows,
        before_ids,
        prune=lambda: lw.cli(capsys, "prune"),
        sleep=time.sleep,
        now=time.monotonic,
        limit=_RECOVERY_WAIT,
    )
    facts: dict[str, Any] = {
        "seed": seed,
        "extra_delay_s": round(extra, 1),
        "killed_row": list(row),
        "row": list(settled) if settled else None,
    }
    ok = settled is not None and settled[1] in ("failed", "ready", "no_change")
    ok = ok and settled is not None and ld.session_id_consistent(row, settled)
    if ok and settled is not None and settled[1] == "failed":
        ok = settled[2] == "runner_lost"
    if settled is not None:
        bill.set("killed draft", settled[4], settled[5])
    world.report.record("kill", "pass" if ok else "FAIL", **facts)
    assert ok and settled is not None, facts
    # Recovery must have stopped the session: nothing of the private state is still live.
    listed = world.call(["claude-session", "list", "--json"], 60.0)
    sessions = json.loads(listed.stdout or "{}").get("sessions", [])
    live = [s["csession_id"] for s in sessions if isinstance(s, dict) and s.get("live")]
    world.report.observed["kill"]["live_after_recovery"] = live
    assert live == [], facts
