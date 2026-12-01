"""The shared state of the billed live run (issues #30 and #42).

``tests/test_live_draft.py`` and ``tests/test_live_suite.py`` (marker ``live``, never in CI) use one
``World``: one private root, one ledger and one report, one retro, one cleanup, so the cost cap
and the cleanup cover the whole ``make live`` run, not one module. The ``world`` fixture is
session-scoped and lives in ``tests/conftest.py``; it is only created by a test that asks for it,
so the default suite never builds it.

Nothing here runs a model by itself. The rails (gate, ledger, allowlist, cleanup) are in
``tests/livedraft.py`` and are checked with fakes by ``tests/test_live_draft_rails.py``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import sys
import textwrap
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from self_improve import draft, gateway, retro, store
from self_improve.cli import main

from . import homeguard
from . import livedraft as ld

REAL_RUN = gateway.run
"""``gateway.run`` as it was when this module was imported, before any rail replaced it: the
notice-route test wraps it with its own one-program allowlist."""
SCRUBBED = ("CLAUDE", "CSESSION", "SELF_IMPROVE", "SESSION_AUDIT", "XDG_", "GIT_")
RETRO_TIMEOUT = 900.0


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
        self.edit_base = ld.Once()
        """The suite's ready proposal (``test_live_suite``): drafted once, used by two cases."""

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
              revisions: 1
            """)
        ld.write_private(self.home / ".config" / "self-improve" / "config.yaml", text, self.home)

    def allow_one_draft(self, label: str) -> None:
        """One draft slot per case, after the cost cap said there is room for a session. An
        ``edit`` reserves a manual slot too (interface.md, edit step 10)."""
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
        doc: dict[str, Any] = {}
        with ld.billed(self.ledger, "retro run") as bill:  # charged also when the call raises
            done = self.call(ld.retro_run_argv(self.settings), RETRO_TIMEOUT)
            try:
                parsed = json.loads(done.stdout)
            except ValueError:
                parsed = {}
            doc = parsed if isinstance(parsed, dict) else {}
            self.cleanup.track(doc.get("csession_id"))
            details = (doc.get("error") or {}).get("details") or {}
            self.cleanup.track(details.get("csession_id"))
            bill.set("retro run", doc.get("cost_usd"), doc.get("num_turns"))
        assert done.returncode == 0 and doc.get("state") == "done", (
            f"retro run exit {done.returncode}: {done.stdout[:400]!r} {done.stderr[-300:]!r}"
        )
        return str(doc["id"])


def build(
    tmp_path_factory: pytest.TempPathFactory, environ: Mapping[str, str], real_home: str
) -> Iterator[World]:
    """The body of the session-scoped ``world`` fixture (``tests/conftest.py``)."""
    try:
        settings = ld.evaluate(environ)
    except ld.LiveSkipped as exc:
        pytest.skip(str(exc))
    except ld.LiveRefused as exc:
        pytest.fail(f"refused: {exc}", pytrace=False)
    resolved = {name: shutil.which(name, path=environ.get("PATH")) for name in ld.PROGRAMS}
    missing = [n for n, p in resolved.items() if p is None]
    if missing or shutil.which("claude", path=environ.get("PATH")) is None:
        pytest.skip(f"not installed: {', '.join(missing) or 'claude'}")
    root = tmp_path_factory.mktemp("livedraft")
    root.chmod(0o700)
    home = root / "home"
    ld.build_home(home, root)
    real_before = homeguard.snapshot(real_home, homeguard.LIVE_WATCHED)
    patch = pytest.MonkeyPatch()
    built: World | None = None
    try:
        for name in list(os.environ):
            if name.startswith(SCRUBBED):
                patch.delenv(name)
        for name in ld.LOGIN_NAMES:
            if environ.get(name):
                patch.setenv(name, environ[name])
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
        ld.check_private(str(root), os.environ, real_home, gateway.home_dir())
        programs = {k: str(v) for k, v in resolved.items()}
        allow, patches = ld.rails_patches(REAL_RUN, programs)
        for name, value in patches.items():
            patch.setattr(gateway, name, value)
        built = World(settings, root, ld.Cleanup(allow))
        built.programs = programs
        ld.write_private(
            home / ".config" / "claude-session" / "config.yaml",
            ld.claude_session_config(environ),
            home,
        )
        print(ld.spend_plan(settings), file=sys.__stderr__, flush=True)
        yield built
    finally:
        try:
            if built is not None:
                finish(built, real_home, real_before)
        finally:
            patch.undo()  # this fixture's own MonkeyPatch, not the test fixture's


def finish(world: World, real_home: str, real_before: homeguard.Snapshot) -> None:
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
    changes = homeguard.diff(real_before, homeguard.snapshot(real_home, homeguard.LIVE_WATCHED))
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


def record_plans(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Record every plan ``draft.parse_plan`` reads (start and resume dry runs), before the
    plan check can refuse it."""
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


def substitute(
    monkeypatch: pytest.MonkeyPatch, finding: dict[str, Any], candidate: dict[str, Any]
) -> None:
    """Read the real retro through session-audit, then swap in a controlled candidate: session-
    audit has no command that writes a retro, so the text under test cannot come from it."""
    monkeypatch.setattr(
        retro,
        "read_retro",
        ld.swap_read_retro(retro.read_retro, dataclasses.replace, finding, candidate),
    )


def proposal_from(doc: Any) -> dict[str, Any]:
    """The proposal a ``propose`` (``{"proposals": [..]}``) or ``edit`` document carries; an
    ``AssertionError`` when the document carries none (an error document, no output)."""
    if isinstance(doc, dict) and doc.get("proposals"):
        proposal = doc["proposals"][0]
    else:
        assert isinstance(doc, dict) and "id" in doc and "state" in doc, doc
        proposal = doc
    assert isinstance(proposal, dict) and "id" in proposal and "state" in proposal, doc
    return proposal  # type: ignore[no-any-return]


def error_session(doc: Any) -> object:
    """The session id an error document names in its details, if any."""
    error = doc.get("error") if isinstance(doc, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    return details.get("csession_id") if isinstance(details, dict) else None


def billed_cli(
    world: World, capsys: pytest.CaptureFixture[str], label: str, *argv: str
) -> tuple[int, Any, dict[str, Any]]:
    """Run one billed command (``propose``, ``edit``) and return ``(exit, document, proposal)``.

    The ledger is charged in a ``finally`` (``ld.billed``) before anything inspects the result:
    the real cost when the proposal carries it, else the reserve, also when the command raised,
    timed out or printed an error document. The session is tracked for cleanup whenever its id is
    known."""
    with ld.billed(world.ledger, label) as bill:
        code, doc = cli(capsys, *argv)
        try:
            proposal = proposal_from(doc)
        except AssertionError:
            world.cleanup.track(error_session(doc))
            raise
        world.track(proposal)
        bill.set(f"{label} {proposal['id']}", proposal.get("cost_usd"), proposal.get("num_turns"))
    return code, doc, proposal


def rows() -> list[tuple[Any, ...]]:
    with store.open_store(read_only=True) as db:  # type: ignore[union-attr]
        sql = f"SELECT {ld.ROW_COLUMNS} FROM proposals ORDER BY created_at"
        return [tuple(r) for r in db.conn.execute(sql).fetchall()]


def apply_once(text: str, replacements: list[dict[str, str]]) -> str:
    for pair in replacements:
        assert text.count(pair["old"]) == 1, "an edit whose old text is not unique"
        text = text.replace(pair["old"], pair["new"], 1)
    return text


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def status_doc(world: World, session_id: str) -> Any:
    done = world.call(["claude-session", "status", session_id, "--json"], 60.0)
    try:
        return done.returncode, (json.loads(done.stdout) if done.stdout.strip() else None)
    except ValueError:
        return done.returncode, None


def status_run(world: World, session_id: str) -> dict[str, Any]:
    """The real ``claude-session status --json`` run object of a session, for the report."""
    code, doc = status_doc(world, session_id)
    return {"status_exit": code, **ld.run_summary(doc)}
