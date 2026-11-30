# ruff: noqa: F811, F401
"""Every interleaving of one ``accept`` with one other command, enumerated (issue #36).

The accept (A) is paused at one of four points of the sequence and the other command (B) runs
to its end in the same process, with its own store connection and its own lock descriptor (a
``flock`` conflicts between descriptors, so the lock really excludes B). The points:

* ``confirmed``: after the confirmation, before the lease (step 11);
* ``hook``: the ``pre-accept`` seam, lease and target lock held, nothing written (step 13);
* ``mid_write``: just before the exchange rename, intent row and ``attempted`` record exist;
* ``written``: the file is swapped, the outcome record is written, the state is not committed.

The real processes (not threads) race in ``test_accept_race.py`` (``-m process``).
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from self_improve import apply, cli, gateway, leases, store

from . import raceutil
from .raceutil import PID2, POST2, accept_argv, invariants, plan_hash, second, state_of, undo_argv
from .test_accept import PID, POST, PRE, ready, row
from .test_apply import (  # noqa: F401  (fixtures)
    applies,
    audit_records,
    clock,
    db,
    leftovers,
    no_tty,
    target,
)

POINTS = ["confirmed", "hook", "mid_write", "written"]


def main(argv: list[str]) -> tuple[int, dict[str, Any]]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    text = out.getvalue().strip()
    return code, (json.loads(text.splitlines()[-1]) if text else {})


def reason(doc: dict[str, Any]) -> str | None:
    return doc.get("error", {}).get("details", {}).get("reason")


class Pause:
    """Run ``other`` once, at ``point`` of the first (outer) accept."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, point: str) -> None:
        self.point = point
        self.result: tuple[int, dict[str, Any]] | None = None
        self.fired = False
        self.other: Callable[[], tuple[int, dict[str, Any]]] = lambda: (0, {})
        real_lock = gateway.file_lock
        monkeypatch.setattr(
            gateway, "file_lock", lambda path, timeout=10.0: real_lock(path, timeout=0.3)
        )
        real_acquire = leases.acquire
        real_exchange = gateway.rename_exchange_at
        real_commit = apply._commit_outcome

        def at(name: str) -> None:
            if name == self.point and not self.fired:
                self.fired = True  # B's own run passes the same points: only A is paused
                self.result = self.other()

        def acquire(db: store.Store, object_id: str) -> Any:
            if object_id == PID:
                at("confirmed")
            return real_acquire(db, object_id)

        def exchange(*a: Any) -> Any:
            at("mid_write")
            return real_exchange(*a)

        def commit(*a: Any, **k: Any) -> Any:
            at("written")
            return real_commit(*a, **k)

        monkeypatch.setattr(leases, "acquire", acquire)
        monkeypatch.setattr(gateway, "rename_exchange_at", exchange)
        monkeypatch.setattr(apply, "_commit_outcome", commit)
        monkeypatch.setattr(apply, "pre_accept_hook", lambda _c, _i: (at("hook"), ())[1])


def race(
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    path: Path,
    other: Callable[[], tuple[int, dict[str, Any]]],
) -> tuple[tuple[int, dict[str, Any]], tuple[int, dict[str, Any]]]:
    pause = Pause(monkeypatch, point)
    pause.other = other
    first = main(accept_argv(path))
    assert pause.result is not None, "the pause point was never reached"
    return first, pause.result


@pytest.mark.parametrize("point", POINTS)
def test_accept_against_accept_has_one_writer_and_one_pair(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    ready(db, target)
    (a_code, a_doc), (b_code, b_doc) = race(
        monkeypatch, point, target, lambda: main(accept_argv(target))
    )
    records = invariants(db, target)
    assert target.read_text() == POST and state_of(db) == "applied"
    assert [r["result"] for r in records] == ["attempted", "applied"]  # one write, one pair
    if point == "confirmed":  # B won everything; A re-read the row and stood down
        assert (b_code, a_code, reason(a_doc)) == (0, 20, "not_ready")
    else:  # A holds the lease: B is refused before it reads anything
        assert (a_code, b_code, reason(b_doc)) == (0, 20, "already_running")


@pytest.mark.parametrize("point", POINTS)
def test_accept_against_reject(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    ready(db, target)
    (a_code, a_doc), (b_code, b_doc) = race(
        monkeypatch, point, target, lambda: main(["--json", "reject", PID])
    )
    records = invariants(db, target)
    if point == "confirmed":  # the reject committed first: the accept writes nothing
        assert (b_code, a_code, reason(a_doc)) == (0, 20, "not_ready")
        assert target.read_text() == PRE and state_of(db) == "rejected" and records == []
    else:
        assert (a_code, b_code, reason(b_doc)) == (0, 20, "already_running")
        assert target.read_text() == POST and state_of(db) == "applied"
        assert [r["result"] for r in records] == ["attempted", "applied"]


@pytest.mark.parametrize("point", POINTS)
def test_accept_against_undo(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    ready(db, target)
    (a_code, _), (b_code, b_doc) = race(monkeypatch, point, target, lambda: main(undo_argv(target)))
    invariants(db, target)
    # An undo of a proposal that is not applied yet is refused; at no point does it write.
    assert a_code == 0 and b_code == 20
    assert reason(b_doc) == ("not_ready" if point == "confirmed" else "already_running")
    assert target.read_text() == POST and state_of(db) == "applied"


@pytest.mark.parametrize("point", POINTS)
def test_accept_against_edit(
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    tmp_path: Path,
    fake_script: Any,
) -> None:
    ready(db, target)
    prompt = tmp_path / "p.txt"
    prompt.write_text("shorter\n")
    (a_code, a_doc), (b_code, b_doc) = race(
        monkeypatch,
        point,
        target,
        lambda: main(["--json", "edit", PID, "--prompt-file", str(prompt)]),
    )
    invariants(db, target)
    assert b_code != 0  # no drafting session exists here: an edit can never succeed
    if point != "confirmed":
        assert reason(b_doc) == "already_running"
    assert (a_code, target.read_text(), state_of(db)) == (0, POST, "applied")


@pytest.mark.parametrize("point", POINTS)
def test_an_edit_that_won_first_makes_the_accept_stand_down(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    """The committed effect of an edit (a new revision) between the confirmation and the lease:
    the accept's step 12 sees another revision and writes nothing."""
    if point != "confirmed":
        pytest.skip("after the lease the revision cannot change (that is the next test)")
    ready(db, target)

    def bump() -> tuple[int, dict[str, Any]]:
        with store.open_store() as other, other.write() as tx:
            tx.execute("UPDATE proposals SET revision = 2 WHERE id = ?", (PID,))
        return 0, {}

    (a_code, a_doc), _ = race(monkeypatch, point, target, bump)
    records = invariants(db, target)
    assert (a_code, reason(a_doc)) == (20, "not_ready")
    assert target.read_text() == PRE and records == [] and state_of(db) == "ready"


@pytest.mark.parametrize("point", POINTS)
def test_a_revision_change_under_the_lease_cannot_happen_so_the_write_wins(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    """Under A's lease every other writer of the row is refused: a compare-and-set update of the
    row by a process that does not hold the lease affects nothing."""
    ready(db, target)

    def foreign() -> tuple[int, dict[str, Any]]:
        with store.open_store() as other, other.write() as tx:
            changed = tx.execute(
                "UPDATE proposals SET state = 'rejected' WHERE id = ? AND state = 'ready'"
                " AND NOT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)"
                " AND NOT EXISTS (SELECT 1 FROM leases WHERE object_id = ?)",
                (PID, PID, PID),
            ).rowcount
        return changed, {}

    if point == "confirmed":
        pytest.skip("no lease yet at this point")
    (a_code, _), (changed, _) = race(monkeypatch, point, target, foreign)
    invariants(db, target)
    assert (a_code, changed, state_of(db)) == (0, 0, "applied")


@pytest.mark.parametrize("point", POINTS)
def test_accept_against_prune(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    ready(db, target)
    (a_code, _), (b_code, _) = race(monkeypatch, point, target, lambda: main(["--json", "prune"]))
    records = invariants(db, target)
    # prune settles nothing of a live apply (its lease is live) and removes no open proposal
    assert (a_code, b_code) == (0, 0)
    assert target.read_text() == POST and state_of(db) == "applied"
    assert [r["result"] for r in records] == ["attempted", "applied"]


@pytest.mark.parametrize("point", POINTS)
def test_two_accepts_of_different_proposals_on_one_file(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    ready(db, target)
    second(db, target)
    (a_code, _), (b_code, b_doc) = race(
        monkeypatch, point, target, lambda: main(accept_argv(target, PID2, edit=True))
    )
    records = invariants(db, target)
    content = target.read_text()
    if point == "confirmed":  # B wrote first; A's step 12 finds the file changed
        assert (b_code, a_code) == (0, 20)
        assert content == POST2 and state_of(db, PID2) == "applied"
        assert state_of(db) == "stale"
    else:  # A holds the lock and the file's lease: B is blocked or finds it changed
        assert (a_code, b_code) == (0, 20)
        assert content == POST and state_of(db) == "applied"
        assert reason(b_doc) in ("already_running", "stale")
        assert state_of(db, PID2) in ("ready", "stale")
    assert POST not in content or POST2 not in content  # never both edits, never a mix
    assert content in (POST, POST2)  # no lost update: one complete, verified result
    assert len(records) == 2 and records[1]["result"] == "applied"
