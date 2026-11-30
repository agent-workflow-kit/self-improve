# ruff: noqa: F811, F401
"""A real ``edit`` racing one ``accept`` of the same proposal (issue #36).

The proposal is drafted by the real ``propose`` path against the fake claude-session (as in
``test_cmd_edit.py``); the accept (A) is paused at one of the points of
``test_accept_interleavings.py`` and a real ``edit`` (B) runs to its end in the same process.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from self_improve import cli, store

from . import test_cmd_edit as ce
from .fakes import FakeScript
from .test_accept_interleavings import POINTS, Pause
from .test_cmd_edit import (  # noqa: F401  (fixtures)
    RETRO,
    candidate,
    fake,
    frozen,
    instruction,
    modes,
    rows,
    set_candidates,
    skill,
    slots,
    work,
    write_config,
    writes_revision,
)
from .test_session import Spy, spy  # noqa: F401  (fixtures)


def run(argv: list[str]) -> tuple[int, dict[str, Any]]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    text = out.getvalue().strip()
    return code, (json.loads(text.splitlines()[-1]) if text else {})


def reason(doc: dict[str, Any]) -> str | None:
    return doc.get("error", {}).get("details", {}).get("reason")


@pytest.mark.parametrize("point", POINTS)
def test_a_real_edit_against_an_accept(
    fake: FakeScript,
    spy: Spy,
    work: Path,
    frozen: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    pid, path = ce.ready(fake, spy, work, frozen, capsys)
    before = path.read_text()
    writes_revision(fake, spy, frozen)
    code, plan = run(["--json", "accept", "--dry-run", pid])
    assert code == 0
    argv = [
        "--json", "accept", "--yes", "--expect-plan", plan["plan_sha256"],
        "--actor", "human:tester", pid,
    ]  # fmt: skip
    prompt = instruction(work)
    pause = Pause(monkeypatch, point, pid)
    pause.other = lambda: run(["--json", "edit", pid, "--prompt-file", str(prompt)])
    a_code, a_doc = run(argv)
    assert pause.result is not None, "the pause point was never reached"
    b_code, b_doc = pause.result
    with store.open_store() as db:
        revision, state = db.conn.execute(
            "SELECT revision, state FROM proposals WHERE id = ?", (pid,)
        ).fetchone()
        assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
        assert db.conn.execute("SELECT COUNT(*) FROM applies").fetchone()[0] == 0
    if point == "confirmed":  # the edit committed its revision first: the accept stands down
        assert b_code == 0 and (a_code, reason(a_doc)) == (20, "not_ready")
        assert (revision, state, path.read_text()) == (2, "ready", before)
    else:  # the accept holds the lease: the edit is refused before it starts a run
        assert (b_code, reason(b_doc)) == (20, "already_running")
        assert (a_code, revision, state) == (0, 1, "applied")
        assert path.read_text() != before
