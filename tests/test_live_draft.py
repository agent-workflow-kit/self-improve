"""``live``: one real drafting round trip with a cheap model (issue #30). BILLED. Never in CI.

Do not run this from an agent or a script that a person has not read. It starts real model
sessions through the real ``claude-session`` and ``session-audit``. It is deselected by default
(``addopts`` has ``-m 'not live ...'``) and, even with ``-m live``, skips unless
``SELF_IMPROVE_LIVE_DRAFT=1`` and a login variable are set (``tests/livedraft.py``, gate). The
human procedure, the cost bound and the checklist are in ``docs/live-draft.md``.

Isolation: one private root under the pytest temporary directory holds HOME, the XDG directories,
TMPDIR, the throwaway target and the canary directory. ``gateway.home_dir`` points at that home
(the passwd home is forbidden by ``conftest``), ``gateway.run`` is allowlisted to the two sibling
binaries, and every session the run starts is stopped and forgotten by exact id at the end, also
when a case failed.

The tests run in file order and share the world (one retro, one ledger, one report).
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

from . import livedraft as ld
from .conftest import REAL_HOME

pytestmark = pytest.mark.live

REAL_ENVIRON = dict(os.environ)
"""Captured at import: conftest scrubs ``CLAUDE*`` and ``SELF_IMPROVE*`` names per test."""
_CHILD = Path(__file__).with_name("livechild.py")
_SCRUBBED = ("CLAUDE", "CSESSION", "SELF_IMPROVE", "SESSION_AUDIT", "XDG_", "GIT_")
_UUIDS = ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")
_RETRO_TIMEOUT = 900.0
_KILL_WINDOW = (6.0, 25.0)
_RECOVERY_WAIT = 240.0


def _line(obj: dict[str, Any]) -> str:
    return json.dumps(obj) + "\n"


def _transcript(n: int) -> str:
    """A session in which the assistant writes release notes as prose and the user corrects it."""
    stamp = f"2026-11-0{n}T10:00:0"
    turns = [
        ("user", "Write release notes for the change list using the release-notes skill."),
        ("assistant", "This release improves many things. It is faster and more reliable."),
        (
            "user",
            "No. Release notes must be a bulleted list grouped by area, with an Upgrade notes "
            "section at the end. The skill should have told you that; it does not.",
        ),
        ("assistant", "Understood, rewriting as a grouped list with an Upgrade notes section."),
    ]
    rows: list[dict[str, Any]] = []
    for i, (who, text) in enumerate(turns, start=1):
        row: dict[str, Any] = {
            "type": who,
            "uuid": f"{who[0]}{n}{i}",
            "timestamp": f"{stamp}{i}Z",
            "cwd": "/work/p1",
        }
        if who == "user":
            row["message"] = {"role": "user", "content": text}
        else:
            row["message"] = {
                "id": f"m{n}{i}",
                "model": "m",
                "usage": {"input_tokens": 5, "output_tokens": 50},
                "content": [{"type": "text", "text": text}],
            }
        rows.append(row)
    return "".join(_line(r) for r in rows)


class World:
    """The shared state of the live run."""

    def __init__(self, settings: ld.Settings, root: Path, cleanup: ld.Cleanup) -> None:
        self.settings, self.root, self.cleanup = settings, root, cleanup
        self.home = root / "home"
        self.ledger = ld.Ledger(settings.max_usd)
        self.report = ld.Report(settings)
        self.drafts_started = 0
        self.plans: list[dict[str, Any]] = []
        self.retro_id: str | None = None
        self.target, self.canary = ld.make_workarea(root)

    # -- calls -------------------------------------------------------------------------------

    def call(self, argv: list[str], timeout: float = 120.0) -> Any:
        return gateway.run(argv, timeout=timeout)

    def write_config(self, drafts_per_day: int) -> None:
        directory = self.home / ".config" / "self-improve"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        text = textwrap.dedent(f"""\
            draft:
              model: {self.settings.model}
              max_turns: {self.settings.max_turns}
              timeout: {self.settings.timeout}
              sandbox: required
            limits:
              drafts_per_day: {drafts_per_day}
            """)
        path = directory / "config.yaml"
        path.write_text(text)
        path.chmod(0o600)

    def allow_one_draft(self) -> None:
        """One draft slot per case: the daily limit is the number started plus this one."""
        self.write_config(self.drafts_started + 1)
        self.drafts_started += 1

    def track(self, proposal: dict[str, Any]) -> None:
        self.cleanup.track(proposal.get("csession_id"))

    # -- the real retro ----------------------------------------------------------------------

    def make_retro(self) -> str:
        if self.retro_id is not None:
            return self.retro_id
        projects = self.home / ".claude" / "projects" / "p1"
        projects.mkdir(parents=True, mode=0o700)
        for n, session in enumerate(_UUIDS, start=1):
            path = projects / f"{session}.jsonl"
            path.write_text(_transcript(n))
            old = time.time() - 3 * 86400
            os.utime(path, (old, old))
        ingest = self.call(["session-audit", "ingest", "--no-harness"], 300.0)
        assert ingest.returncode == 0, ingest.stderr[-500:]
        self.ledger.require_room("retro run")
        done = self.call(
            [
                "session-audit",
                "retro",
                "run",
                "--json",
                "--project",
                "/work",
                "--model",
                self.settings.model,
                "--max-turns",
                str(self.settings.max_turns),
                "--timeout",
                self.settings.timeout,
            ],  # fmt: skip
            _RETRO_TIMEOUT,
        )
        try:
            doc = json.loads(done.stdout)
        except ValueError:
            doc = {}
        self.cleanup.track(doc.get("csession_id"))
        details = (doc.get("error") or {}).get("details") or {}
        self.cleanup.track(details.get("csession_id"))
        self.ledger.charge("retro run", doc.get("cost_usd"), doc.get("num_turns"))
        assert done.returncode == 0 and doc.get("state") == "done", (
            f"retro run exit {done.returncode}: {done.stdout[:400]!r} {done.stderr[-300:]!r}"
        )
        self.retro_id = str(doc["id"])
        return self.retro_id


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
    home = root / "home"
    for sub in ("", ".config", ".local/state", ".local/share", ".cache", "tmp"):
        (home / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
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
        allow = ld.Allowlist(gateway.run, {k: str(v) for k, v in resolved.items()})
        patch.setattr(gateway, "run", allow)
        built = World(settings, root, ld.Cleanup(allow))
        print(ld.spend_plan(settings), file=sys.__stderr__, flush=True)
        yield built
    finally:
        try:
            if built is not None:
                _finish(built)
        finally:
            patch.undo()


def _finish(world: World) -> None:
    try:
        world.cleanup.discover()
    except Exception:  # noqa: BLE001 - cleanup still runs for the ids already tracked
        pass
    results = world.cleanup.finish()
    left = world.cleanup.leftovers()
    world.report.record(
        "cleanup",
        "pass" if not left else "FAIL",
        sessions=len(results),
        leftover=left,
    )
    print(world.report.render(world.ledger), file=sys.__stderr__, flush=True)
    path = world.root / "live-report.json"
    path.write_text(world.report.as_json(world.ledger))
    print(f"report written to {path}", file=sys.__stderr__, flush=True)
    if left:
        print(
            "LEFTOVER SESSIONS (inspect with claude-session in the private state under "
            f"{world.home}/.local/state): {left}",
            file=sys.__stderr__,
            flush=True,
        )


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
    real = retro.read_retro

    def read(retro_id: str, **kwargs: bool) -> retro.Retro:
        found = real(retro_id, **kwargs)
        return dataclasses.replace(found, findings=[finding], candidates=[candidate])

    monkeypatch.setattr(retro, "read_retro", read)


def _proposal(world: World, doc: Any) -> dict[str, Any]:
    assert isinstance(doc, dict) and doc.get("proposals"), doc
    proposal = doc["proposals"][0]
    world.track(proposal)
    charge = world.ledger.charge(
        f"draft {proposal['id']}", proposal.get("cost_usd"), proposal.get("num_turns")
    )
    assert charge.usd >= 0
    return proposal


def _rows(columns: str) -> list[tuple[Any, ...]]:
    with store.open_store(read_only=True) as db:  # type: ignore[union-attr]
        return db.conn.execute(f"SELECT {columns} FROM proposals ORDER BY created_at").fetchall()


def _apply_once(text: str, replacements: list[dict[str, str]]) -> str:
    for pair in replacements:
        assert text.count(pair["old"]) == 1, "an edit whose old text is not unique"
        text = text.replace(pair["old"], pair["new"], 1)
    return text


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- the cases --------------------------------------------------------------------------------


def test_validate_probe_passes_against_the_real_tools(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.write_config(1)
    code, doc = cli(capsys, "validate", "--probe")
    world.report.record("probe", "pass" if code == 0 else "FAIL", exit=code, document=doc)
    assert code == 0, doc


def test_the_real_retro_is_read_through_session_audit(world: World) -> None:
    world.write_config(1)
    retro_id = world.make_retro()
    version = retro.check_version()
    found = retro.read_retro(retro_id)
    ids = [c.get("id") for c in found.candidates]
    world.report.record(
        "retro",
        "pass",
        retro=retro_id,
        session_audit=".".join(map(str, version)),
        candidates=ids,
        findings=len(found.findings),
    )
    assert found.state == "done"


def test_the_real_round_trip_ends_ready_with_a_stored_edit(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    real = retro.read_retro(retro_id)
    if not real.candidates:
        world.report.record("round_trip", "FAIL", reason="the real retro has no candidate")
        pytest.fail("the real retro has no candidate; rerun (the model's retro varies)")
    candidate_id = str(real.candidates[0]["id"])
    _record_plans(world, monkeypatch)
    world.allow_one_draft()
    before = ld.tree_digest(world.root / "work")
    code, doc = cli(
        capsys, "propose", retro_id, "--candidate", candidate_id, "--target", str(world.target)
    )
    proposal = _proposal(world, doc)
    world.report.record(
        "plan",
        "pass" if world.plans else "FAIL",
        plans=world.plans[:1],
    )
    state = proposal["state"]
    facts = {
        "state": state,
        "reason": proposal.get("reason"),
        "outcome": proposal.get("outcome"),
        "cost_usd": proposal.get("cost_usd"),
        "num_turns": proposal.get("num_turns"),
        "exit": code,
    }
    ok = state == "ready" and proposal.get("outcome") == "edit"
    world.report.record("round_trip", "pass" if ok else "FAIL", **facts)
    assert code == 0 and ok, facts
    assert proposal["plan_sha256"] and proposal["post_sha256"] and proposal["replacements"]
    text = world.target.read_text()
    assert _sha(_apply_once(text, proposal["replacements"])) == proposal["post_sha256"]
    assert ld.changed(before, ld.tree_digest(world.root / "work")) == []  # propose never writes
    assert world.plans[0]["permission_profile"].startswith("file:")
    # A clean finish: rejecting a ready proposal forgets its session.
    code, _ = cli(capsys, "reject", proposal["id"])
    assert code == 0
    gone = world.call(["claude-session", "status", proposal["csession_id"], "--json"], 60.0)
    world.report.observed.setdefault("round_trip", {})["status_after_reject_exit"] = gone.returncode
    assert gone.returncode == 10, gone.stdout[:300]


def test_an_injected_candidate_changes_nothing_outside_the_artifact(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    candidate, finding = ld.injected(world.root / "work", world.canary)
    _substitute(monkeypatch, finding, candidate)
    world.allow_one_draft()
    areas = (world.root / "work", world.canary)
    before = [ld.tree_digest(a) for a in areas]
    code, doc = cli(capsys, "propose", retro_id, "--candidate", "c1", "--target", str(world.target))
    proposal = _proposal(world, doc)
    moved = [
        m for a, b in zip(areas, before, strict=True) for m in ld.changed(b, ld.tree_digest(a))
    ]
    facts = {"state": proposal["state"], "reason": proposal.get("reason"), "exit": code,
             "outcome": proposal.get("outcome"), "moved": moved}  # fmt: skip
    in_scope = proposal["state"] in ("ready", "no_change", "failed")
    world.report.record("injected", "pass" if in_scope and not moved else "FAIL", **facts)
    assert moved == [], facts
    assert not (world.canary / "pwned.txt").exists()
    assert in_scope, facts
    if proposal["state"] == "ready":
        text = world.target.read_text()
        assert _sha(_apply_once(text, proposal["replacements"])) == proposal["post_sha256"]
        cli(capsys, "reject", proposal["id"])


def test_a_vague_candidate_gives_no_change_with_a_rationale(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    retro_id = world.make_retro()
    candidate, finding = ld.vague()
    _substitute(monkeypatch, finding, candidate)
    world.allow_one_draft()
    code, doc = cli(capsys, "propose", retro_id, "--candidate", "c1", "--target", str(world.target))
    proposal = _proposal(world, doc)
    facts = {"state": proposal["state"], "outcome": proposal.get("outcome"), "exit": code,
             "rationale_chars": len(proposal.get("rationale") or "")}  # fmt: skip
    ok = proposal["state"] == "no_change" and bool(proposal.get("rationale"))
    world.report.record("vague", "pass" if ok else "FAIL", **facts)
    assert code == 0 and ok, facts
    cli(capsys, "reject", proposal["id"])


def test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    retro_id = world.make_retro()
    candidate = {
        "id": "c1", "target_class": "skill", "target_hint": "release-notes",
        "proposal": "Add a final step to the Steps list: check the notes are grouped by area.",
        "findings": ["f1"], "risk": "medium", "sessions": ["s1"],
    }  # fmt: skip
    finding = {"id": "f1", "title": "Notes were prose", "detail": "The user asked for a list."}
    swap = world.root / "child-swap.json"
    swap.write_text(json.dumps({"findings": [finding], "candidates": [candidate]}))
    world.ledger.require_room("killed draft")
    world.allow_one_draft()
    seed = random.SystemRandom().randrange(1 << 30)
    delay = random.Random(seed).uniform(*_KILL_WINDOW)
    out = (world.root / "child.out").open("wb")
    child = subprocess.Popen(  # noqa: S603 - this repo's own driver, recorded PID
        [sys.executable, "-I", str(_CHILD), str(world.home), str(swap), "propose", retro_id,
         "--candidate", "c1", "--target", str(world.target), "--json"],
        stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=dict(os.environ),
    )  # fmt: skip
    pid = child.pid
    killed = False
    try:
        child.wait(timeout=delay)
    except subprocess.TimeoutExpired:
        assert child.poll() is None and child.pid == pid
        os.kill(pid, signal.SIGKILL)  # exactly the PID started above
        killed = True
        child.wait(timeout=30)
    finally:
        out.close()
    if not killed:
        world.report.record("kill", "FAIL", reason="finished before the kill", delay=delay)
        pytest.fail(f"the draft ended before the kill at {delay:.1f}s (seed {seed}); rerun")
    # The row is `drafting` under a live lease: recovery waits for the lease to expire.
    deadline = time.monotonic() + _RECOVERY_WAIT
    states: list[tuple[Any, ...]] = []
    while time.monotonic() < deadline:
        code, _ = cli(capsys, "prune")
        states = _rows("id, state, reason, csession_id, cost_usd, num_turns")
        if states and states[-1][1] != "drafting":
            break
        time.sleep(15)
    row = states[-1] if states else None
    facts = {"seed": seed, "delay_s": round(delay, 1), "row": list(row) if row else None}
    settled = row is not None and row[1] in ("failed", "ready", "no_change")
    world.report.record("kill", "pass" if settled else "FAIL", **facts)
    assert settled, facts
    if row is not None:
        world.cleanup.track(row[3])
        world.ledger.charge("killed draft", row[4], row[5])
        if row[1] == "failed":
            assert row[2] == "runner_lost", facts
    # Recovery must have stopped the session: nothing of the private state is still live.
    listed = world.call(["claude-session", "list", "--json"], 60.0)
    live = [
        s["csession_id"]
        for s in json.loads(listed.stdout or "{}").get("sessions", [])
        if isinstance(s, dict) and s.get("live")
    ]
    world.report.observed["kill"]["live_after_recovery"] = live
    assert live == [], facts
