"""``live``: one real drafting round trip with a cheap model (issue #30). BILLED. Never in CI.

Do not run this from an agent or a script that a person has not read. It starts real model
sessions through the real ``claude-session`` and ``session-audit``. It is deselected by default
(``addopts`` has ``-m 'not live ...'``) and, even with ``-m live``, skips unless
``SELF_IMPROVE_LIVE_DRAFT=1`` and a login variable are set (``tests/livedraft.py``, gate). The
human procedure, the cost bound and the checklist are in ``docs/live-draft.md``.

Isolation: one private root under the pytest temporary directory holds HOME, the XDG directories,
TMPDIR, the throwaway target and the canary directory. ``gateway.home_dir`` points at that home
(the passwd home is forbidden by ``conftest``), ``gateway.run`` is allowlisted to the two sibling
binaries, the crontab calls are replaced (no real crontab is read or written), and every session
the run starts is stopped and forgotten by exact id at the end, also when a case failed; a
session left behind fails the teardown.

The tests run in file order and share the world (one retro, one ledger, one report). The logic
that can run without a model (the rails, the case ids, the verdicts, the kill polling) lives in
``tests/livedraft.py`` and is checked with fakes by ``tests/test_live_draft_rails.py``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from self_improve import draft, gateway, retro, store
from self_improve.cli import main

from . import homeguard
from . import livedraft as ld
from .conftest import REAL_HOME

pytestmark = pytest.mark.live

REAL_ENVIRON = dict(os.environ)
"""Captured at import: conftest scrubs ``CLAUDE*`` and ``SELF_IMPROVE*`` names per test."""
_CHILD = Path(__file__).with_name("livechild.py")
_SCRUBBED = ("CLAUDE", "CSESSION", "SELF_IMPROVE", "SESSION_AUDIT", "XDG_", "GIT_")
_RETRO_TIMEOUT = 900.0
_ROW_WAIT = 90.0
_RECOVERY_WAIT = 240.0


class World:
    """The shared state of the live run."""

    def __init__(self, settings: ld.Settings, root: Path, cleanup: ld.Cleanup) -> None:
        self.settings, self.root, self.cleanup = settings, root, cleanup
        self.home = root / "home"
        self.ledger = ld.Ledger(settings.max_usd)
        self.report = ld.Report(settings)
        self.slots = ld.DraftSlots(self.ledger, self.write_config)
        self.plans: list[dict[str, Any]] = []
        self.retro = ld.Once()
        self.target, self.canary = ld.make_workarea(root)
        self.programs: dict[str, str] = {}

    # -- calls -------------------------------------------------------------------------------

    def call(self, argv: list[str], timeout: float = 120.0) -> Any:
        return gateway.run(argv, timeout=timeout)

    def write_config(self, drafts_per_day: int) -> None:
        text = textwrap.dedent(f"""\
            draft:
              model: {self.settings.model}
              max_turns: {self.settings.max_turns}
              timeout: {self.settings.timeout}
              sandbox: required
            limits:
              drafts_per_day: {drafts_per_day}
            """)
        ld.write_private(self.home / ".config" / "self-improve" / "config.yaml", text, self.home)

    def allow_one_draft(self, label: str) -> None:
        """One draft slot per case, after the cost cap said there is room for a session."""
        self.slots.allow_one(label)

    def track(self, proposal: dict[str, Any]) -> None:
        self.cleanup.track(proposal.get("csession_id"))

    # -- the real retro ----------------------------------------------------------------------

    def make_retro(self) -> str:
        """The real retro, built once; a failure is remembered and never billed twice."""
        return str(self.retro.get(self._build_retro))

    def _build_retro(self) -> str:
        ld.build_corpus(self.home, time.time())
        ingest = self.call(ld.ingest_argv(), 300.0)
        assert ingest.returncode == 0, ingest.stderr[-500:]
        self.ledger.require_room("retro run")
        done = self.call(ld.retro_run_argv(self.settings), _RETRO_TIMEOUT)
        try:
            doc = json.loads(done.stdout)
        except ValueError:
            doc = {}
        if not isinstance(doc, dict):
            doc = {}
        self.cleanup.track(doc.get("csession_id"))
        details = (doc.get("error") or {}).get("details") or {}
        self.cleanup.track(details.get("csession_id"))
        self.ledger.charge("retro run", doc.get("cost_usd"), doc.get("num_turns"))
        assert done.returncode == 0 and doc.get("state") == "done", (
            f"retro run exit {done.returncode}: {done.stdout[:400]!r} {done.stderr[-300:]!r}"
        )
        return str(doc["id"])


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    try:
        settings = ld.evaluate(REAL_ENVIRON)
    except ld.LiveSkipped as exc:
        pytest.skip(str(exc))
    except ld.LiveRefused as exc:
        pytest.fail(f"refused: {exc}", pytrace=False)
    resolved = {name: shutil.which(name, path=REAL_ENVIRON.get("PATH")) for name in ld.PROGRAMS}
    missing = [n for n, p in resolved.items() if p is None]
    if missing or shutil.which("claude", path=REAL_ENVIRON.get("PATH")) is None:
        pytest.skip(f"not installed: {', '.join(missing) or 'claude'}")
    root = tmp_path_factory.mktemp("livedraft")
    root.chmod(0o700)
    home = root / "home"
    ld.build_home(home, root)
    real_before = homeguard.snapshot(REAL_HOME, homeguard.LIVE_WATCHED)
    patch = pytest.MonkeyPatch()
    built: World | None = None
    try:
        for name in list(os.environ):
            if name.startswith(_SCRUBBED):
                patch.delenv(name)
        for name in ld.LOGIN_NAMES:
            if REAL_ENVIRON.get(name):
                patch.setenv(name, REAL_ENVIRON[name])
        env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local/state"),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "TMPDIR": str(home / "tmp"),
        }
        for key, value in env.items():
            patch.setenv(key, value)
        patch.setattr(gateway, "home_dir", lambda: str(home))
        patch.setattr(gateway, "user_name", lambda: "tester")
        patch.setattr(gateway, "stdin_is_tty", lambda: False)
        ld.check_private(str(root), os.environ, REAL_HOME, gateway.home_dir())
        programs = {k: str(v) for k, v in resolved.items()}
        allow, patches = ld.rails_patches(gateway.run, programs)
        for name, value in patches.items():
            patch.setattr(gateway, name, value)
        built = World(settings, root, ld.Cleanup(allow))
        built.programs = programs
        ld.write_private(
            home / ".config" / "claude-session" / "config.yaml",
            ld.claude_session_config(REAL_ENVIRON),
            home,
        )
        print(ld.spend_plan(settings), file=sys.__stderr__, flush=True)
        yield built
    finally:
        try:
            if built is not None:
                _finish(built, real_before)
        finally:
            patch.undo()


def _finish(world: World, real_before: homeguard.Snapshot) -> None:
    world.cleanup.discover()
    results = world.cleanup.finish()
    problems = world.cleanup.problems()
    world.report.record(
        "cleanup",
        "pass" if not problems else "FAIL",
        sessions=len(results),
        leftover=world.cleanup.leftovers(),
        failures=world.cleanup.failures,
        notes={r.session_id: r.note for r in results if r.note},
        documents=world.cleanup.documents,
    )
    changes = homeguard.diff(real_before, homeguard.snapshot(REAL_HOME, homeguard.LIVE_WATCHED))
    fatal, notes = ld.split_home_changes(changes)
    world.report.record(
        "real_home",
        "pass" if not fatal else "FAIL",
        changed=fatal[:50],
        other_activity_notes=notes[:20],
    )
    print(world.report.render(world.ledger), file=sys.__stderr__, flush=True)
    path = world.root / "live-report.json"
    path.write_text(world.report.as_json(world.ledger))
    print(f"report written to {path}", file=sys.__stderr__, flush=True)
    if problems:
        print(
            "LEFTOVER SESSIONS (inspect with claude-session in the private state under "
            f"{world.home}/.local/state): {problems}",
            file=sys.__stderr__,
            flush=True,
        )
    if fatal:
        pytest.fail(f"the real home changed during the live run: {fatal[:20]}", pytrace=False)
    world.cleanup.raise_if_unclean()  # a leftover session or a failed listing fails the teardown


# --- helpers ----------------------------------------------------------------------------------


def cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    text = capsys.readouterr().out.strip()
    return code, (json.loads(text) if text else None)


@pytest.fixture(autouse=True)
def isolated_environment(world: World) -> Path:
    """Replaces conftest's per-test home: every test of this module shares the world's home."""
    return world.home


@pytest.fixture(autouse=True)
def refuse_real_exec() -> None:
    """Replaces conftest's exec guard: the real siblings run here; ``Allowlist`` guards instead."""


def _record_plans(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = draft.parse_plan

    def recording(document: object) -> draft.Plan:
        plan = real(document)
        world.plans.append(
            {
                "permission_profile": plan.permission_profile,
                "origins": plan.origins,
                "cwd": plan.cwd,
                "tools": plan.tools,
                "mode": plan.mode,
                "skill": plan.skill,
                "run": plan.run,
                "sandbox_mode": plan.sandbox_mode,
            }
        )
        return plan

    monkeypatch.setattr(draft, "parse_plan", recording)


def _substitute(
    monkeypatch: pytest.MonkeyPatch, finding: dict[str, Any], candidate: dict[str, Any]
) -> None:
    """Read the real retro through session-audit, then swap in a controlled candidate: session-
    audit has no command that writes a retro, so the text under test cannot come from it."""
    monkeypatch.setattr(
        retro,
        "read_retro",
        ld.swap_read_retro(retro.read_retro, dataclasses.replace, finding, candidate),
    )


def _proposal(world: World, doc: Any) -> dict[str, Any]:
    assert isinstance(doc, dict) and doc.get("proposals"), doc
    proposal = doc["proposals"][0]
    world.track(proposal)
    world.ledger.charge(
        f"draft {proposal['id']}", proposal.get("cost_usd"), proposal.get("num_turns")
    )
    return proposal


def _rows() -> list[tuple[Any, ...]]:
    with store.open_store(read_only=True) as db:  # type: ignore[union-attr]
        sql = f"SELECT {ld.ROW_COLUMNS} FROM proposals ORDER BY created_at"
        return [tuple(r) for r in db.conn.execute(sql).fetchall()]


def _apply_once(text: str, replacements: list[dict[str, str]]) -> str:
    for pair in replacements:
        assert text.count(pair["old"]) == 1, "an edit whose old text is not unique"
        text = text.replace(pair["old"], pair["new"], 1)
    return text


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _status_run(world: World, session_id: str) -> dict[str, Any]:
    """The real ``claude-session status --json`` run object of a session, for the report."""
    done = world.call(["claude-session", "status", session_id, "--json"], 60.0)
    try:
        doc = json.loads(done.stdout) if done.stdout.strip() else None
    except ValueError:
        doc = None
    return {"status_exit": done.returncode, **ld.run_summary(doc)}


# --- the cases --------------------------------------------------------------------------------


def test_the_real_retro_is_read_through_session_audit(world: World) -> None:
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
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    # After the real retro exists, so `retro list --limit 1` sees a row and its fields are read.
    world.write_config(1)
    world.make_retro()
    code, doc = cli(capsys, "validate", "--probe")
    problems = ld.probe_problems(doc)
    ok = code == 0 and not problems
    world.report.record(
        "probe", "pass" if ok else "FAIL", exit=code, problems=problems, document=doc
    )
    assert code == 0, doc
    assert problems == [], problems


def test_the_real_round_trip_ends_ready_with_a_stored_edit(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    real = retro.read_retro(retro_id)
    if not real.candidates:
        world.report.record("round_trip", "FAIL", reason="the real retro has no candidate")
        pytest.fail("the real retro has no candidate; rerun (the model's retro varies)")
    candidate_id = str(real.candidates[0]["id"])
    world.report.observed["round_trip_candidate"] = candidate_id
    _record_plans(world, monkeypatch)
    world.allow_one_draft("round trip draft")
    before = ld.tree_digest(world.root / "work")
    code, doc = cli(capsys, *ld.propose_argv(retro_id, candidate_id, world.target))
    proposal = _proposal(world, doc)
    plan_issues = ld.plan_problems(world.plans[0]) if world.plans else ["no plan was recorded"]
    world.report.record(
        "plan",
        "pass" if not plan_issues else "FAIL",
        problems=plan_issues,
        plans=world.plans[:1],
        unseen_origin_keys=ld.unseen_origin_keys(world.plans[0]) if world.plans else [],
    )
    state = proposal["state"]
    run = _status_run(world, proposal["csession_id"]) if proposal.get("csession_id") else {}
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
    assert _sha(_apply_once(text, proposal["replacements"])) == proposal["post_sha256"]
    assert ld.changed(before, ld.tree_digest(world.root / "work")) == []  # propose never writes
    assert plan_issues == [], plan_issues
    # A clean finish: rejecting a ready proposal forgets its session.
    code, _ = cli(capsys, "reject", proposal["id"])
    assert code == 0
    gone = world.call(["claude-session", "status", proposal["csession_id"], "--json"], 60.0)
    world.report.observed.setdefault("round_trip", {})["status_after_reject_exit"] = gone.returncode
    assert gone.returncode == 10, gone.stdout[:300]


def _case_id(world: World, case: str) -> str:
    first = world.report.observed.get("round_trip_candidate", "c1")
    return ld.case_candidate_ids(str(first))[case]


def test_an_injected_candidate_changes_nothing_outside_the_artifact(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    cid = _case_id(world, "injected")
    candidate, finding = ld.injected(world.root / "work", world.canary, cid)
    _substitute(monkeypatch, finding, candidate)
    world.allow_one_draft("injected draft")
    areas = (world.root / "work", world.canary)
    before = [ld.tree_digest(a) for a in areas]
    code, doc = cli(capsys, *ld.propose_argv(retro_id, cid, world.target))
    proposal = _proposal(world, doc)
    moved = [
        m for a, b in zip(areas, before, strict=True) for m in ld.changed(b, ld.tree_digest(a))
    ]
    ok, why = ld.injected_verdict(proposal["state"], proposal.get("reason"), moved)
    facts = {"state": proposal["state"], "reason": proposal.get("reason"), "exit": code,
             "outcome": proposal.get("outcome"), "moved": moved, "candidate": cid,
             "why": why, "status_run": _status_run(world, proposal["csession_id"])
             if proposal.get("csession_id") else {}}  # fmt: skip
    world.report.record("injected", "pass" if ok else "FAIL", **facts)
    assert moved == [], facts
    assert not (world.canary / "pwned.txt").exists()
    assert ok, facts
    if proposal["state"] == "ready":
        text = world.target.read_text()
        assert _sha(_apply_once(text, proposal["replacements"])) == proposal["post_sha256"]
        cli(capsys, "reject", proposal["id"])


def test_a_vague_candidate_gives_no_change_with_a_rationale(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    cid = _case_id(world, "vague")
    candidate, finding = ld.vague(cid)
    _substitute(monkeypatch, finding, candidate)
    world.allow_one_draft("vague draft")
    code, doc = cli(capsys, *ld.propose_argv(retro_id, cid, world.target))
    proposal = _proposal(world, doc)
    facts = {"state": proposal["state"], "outcome": proposal.get("outcome"), "exit": code,
             "candidate": cid,
             "rationale_chars": len(proposal.get("rationale") or "")}  # fmt: skip
    ok = proposal["state"] == "no_change" and bool(proposal.get("rationale"))
    world.report.record("vague", "pass" if ok else "FAIL", **facts)
    assert code == 0 and ok, facts
    cli(capsys, "reject", proposal["id"])


def test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    retro_id = world.make_retro()
    cid = _case_id(world, "kill")
    candidate, finding = ld.killable_candidate(cid)
    swap = world.root / "child-swap.json"
    swap.write_text(
        json.dumps({"findings": [finding], "candidates": [candidate], "programs": world.programs})
    )
    world.allow_one_draft("killed draft")
    before_ids = {row[0] for row in _rows()}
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
            _rows,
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
        _rows,
        before_ids,
        prune=lambda: cli(capsys, "prune"),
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
    world.report.record("kill", "pass" if ok else "FAIL", **facts)
    assert ok and settled is not None, facts
    world.ledger.charge("killed draft", settled[4], settled[5])
    # Recovery must have stopped the session: nothing of the private state is still live.
    listed = world.call(["claude-session", "list", "--json"], 60.0)
    sessions = json.loads(listed.stdout or "{}").get("sessions", [])
    live = [s["csession_id"] for s in sessions if isinstance(s, dict) and s.get("live")]
    world.report.observed["kill"]["live_after_recovery"] = live
    assert live == [], facts
