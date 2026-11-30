"""Shared pieces of the concurrency proofs (issue #36): two proposals on one file, the audit
pairing check and the end-state invariants every interleaving must keep."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from self_improve import audit, plan, store

from .test_accept import HUMAN, PID, PRE, ready, row, sha

PID2 = "sp-bbbbbbbb"
PAIRS2 = [{"old": "Keep notes short.", "new": "Keep notes brief."}]
POST2 = PRE.replace("Keep notes short.", "Keep notes brief.")


def second(db: store.Store, path: Path, pid: str = PID2) -> None:
    """A second ready proposal on the same file (a different edit of the same bytes)."""
    ready(
        db,
        path,
        pid,
        replacements=json.dumps(PAIRS2),
        post_sha256=sha(POST2),
        candidate_id="c2",
    )


def plan_hash(path: Path, pid: str = PID, edit: bool = False) -> str:
    """The plan hash of ``accept`` for ``pid``: the first edit (``PAIRS``) or the other one."""
    if not edit:
        from .test_accept import expected_plan

        return expected_plan(path, proposal_id=pid).sha256()
    return plan.Plan(
        action="accept",
        proposal_id=pid,
        revision=1,
        path=str(path),
        tier="ordinary",
        pre_sha256=sha(PRE),
        size=len(PRE.encode()),
        edit_sha256=plan.edit_sha256([(p["old"], p["new"]) for p in PAIRS2]),
        post_sha256=sha(POST2),
    ).sha256()


def accept_argv(path: Path, pid: str = PID, edit: bool = False) -> list[str]:
    return ["--json", "accept", "--yes", "--expect-plan", plan_hash(path, pid, edit), *HUMAN, pid]


def undo_argv(path: Path, pid: str = PID) -> list[str]:
    from .test_accept import POST, expected_plan

    text = POST
    h = expected_plan(
        path,
        proposal_id=pid,
        action="undo",
        pre_sha256=sha(text),
        size=len(text.encode()),
        post_sha256=sha(PRE),
        edit_sha256=None,
    ).sha256()
    return ["--json", "undo", "--yes", "--expect-plan", h, *HUMAN, pid]


def pairing(records: list[dict[str, Any]]) -> dict[str, list[str]]:
    """``attempt_id`` -> its results in file order. Every attempt has ``attempted`` first and
    exactly one outcome after it: anything else is a broken pair."""
    by: dict[str, list[str]] = {}
    for record in records:
        by.setdefault(record["attempt_id"], []).append(record["result"])
    for attempt, results in by.items():
        assert results[0] == "attempted", (attempt, results)
        assert len(results) == 2 and results[1] != "attempted", (attempt, results)
    return by


def invariants(db: store.Store, path: Path) -> list[dict[str, Any]]:
    """What must hold after every interleaving once all racers have exited."""
    assert db.conn.execute("SELECT COUNT(*) FROM applies").fetchone()[0] == 0, "stuck intent row"
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0, "leaked lease"
    assert [n for n in os.listdir(path.parent) if n.startswith(".si-")] == []
    records = audit.read(0)
    pairing(records)
    return records


def state_of(db: store.Store, pid: str = PID) -> str:
    return row(db, pid)["state"]
