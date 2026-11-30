"""``accept`` and ``undo`` up to the human confirmation (issue #33): the Accept order table.

Real files in the private home, a real store, a fake terminal (``tests/faketty.py``); the write
sequence is not under test (#34, #35), so the executor is replaced by a recorder.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from self_improve import applyflow, cli, gateway, parse, plan, store
from self_improve.commands import cmd_accept, cmd_undo
from tests.fakes import FakeScript
from tests.golden import Golden
from tests.schemacheck import assert_valid

from . import faketty

NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
KEY = "a" * 64
SNAPSHOT: dict[str, Any] = {
    "target_class": "skill",
    "target_hint": "demo",
    "proposal": "Run tests first.",
    "findings": [{"id": "f1", "title": "Skipped tests", "detail": None}],
    "risk": "medium",
    "sessions": ["s1"],
}
PRE = "# Review\n\nAlways run tests.\nKeep notes short.\n\nDone.\n"
PAIRS = [{"old": "Always run tests.", "new": "Run tests first."}]
POST = PRE.replace("Always run tests.", "Run tests first.")
PID = "sp-aaaaaaaa"
HUMAN = ("--actor", "human:tester")


def sha(text: str | bytes) -> str:
    data = text.encode() if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch, isolated_environment: Path) -> None:
    monkeypatch.setattr(gateway, "now", lambda: NOW)
    for d in (isolated_environment, isolated_environment / ".config"):
        d.chmod(0o755)


@pytest.fixture
def db(isolated_environment: Path) -> Iterator[store.Store]:
    with store.open_store() as s:
        yield s


@pytest.fixture
def target(isolated_environment: Path) -> Path:
    path = isolated_environment / "w" / "skills" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(PRE)
    path.chmod(0o644)
    return path


class Executor:
    """Stands in for the write sequence: records the hand-off."""

    def __init__(self) -> None:
        self.plans: list[applyflow.ConfirmedPlan] = []
        self.live_lease_during: list[bool] = []

    def __call__(self, confirmed: applyflow.ConfirmedPlan, _inv: Any) -> int:
        self.plans.append(confirmed)
        conn = confirmed.db.conn
        row = conn.execute("SELECT 1 FROM leases WHERE object_id = ?", (PID,)).fetchone()
        self.live_lease_during.append(row is not None)
        return 0


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> Executor:
    ex = Executor()
    monkeypatch.setattr(cmd_accept, "execute", ex)
    monkeypatch.setattr(cmd_undo, "execute", ex)
    return ex


def put(db: store.Store, pid: str = PID, state: str = "ready", **kw: Any) -> None:
    row: dict[str, Any] = {
        "id": pid,
        "retro_id": "ra-aaaaaaaa",
        "retro_key": KEY,
        "candidate_id": "c1",
        "candidate": json.dumps(SNAPSHOT),
        "dedupe_key": pid,
        "state": state,
        "created_at": store.format_ts(NOW),
        "updated_at": store.format_ts(NOW),
    }
    row.update(kw)
    cols = ", ".join(row)
    with db.write() as tx:
        tx.execute(
            f"INSERT INTO proposals ({cols}) VALUES ({', '.join('?' for _ in row)})",
            list(row.values()),
        )


def ready(db: store.Store, path: Path, pid: str = PID, **kw: Any) -> None:
    fields: dict[str, Any] = {
        "target_path": str(path),
        "tier": "ordinary",
        "source": "flag",
        "outcome": "edit",
        "revision": 1,
        "rationale": "Because.",
        "replacements": json.dumps(PAIRS),
        "pre_sha256": sha(PRE),
        "post_sha256": sha(POST),
        "plan_sha256": "c" * 64,
        "target_sha256": sha(PRE),
        "target_size": len(PRE),
    }
    fields.update(kw)
    put(db, pid, "ready", **fields)


def applied(db: store.Store, path: Path, pid: str = PID, state: str = "applied", **kw: Any) -> None:
    fields: dict[str, Any] = {
        "target_path": str(path),
        "tier": "ordinary",
        "source": "flag",
        "outcome": "edit",
        "revision": 1,
        "replacements": json.dumps(PAIRS),
        "pre_sha256": sha(PRE),
        "post_sha256": sha(POST),
        "target_sha256": sha(PRE),
        "target_size": len(PRE),
        "applied_at": store.format_ts(NOW),
    }
    if state == "undone":
        fields["undone_at"] = fields["finished_at"] = store.format_ts(NOW)
    fields.update(kw)
    put(db, pid, state, **fields)


def backup(db: store.Store, text: str | bytes = PRE, pid: str = PID) -> Path:
    folder = db.path.parent / "backups" / pid
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / "pre"
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    path.chmod(0o600)
    return path


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def row(db: store.Store, pid: str = PID) -> dict[str, Any]:
    cur = db.conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,))
    names = [c[0] for c in cur.description]
    return dict(zip(names, cur.fetchone(), strict=True))


def error(out: str) -> dict[str, Any]:
    doc = json.loads(out)
    assert_valid(doc, "cli/error.json")
    return doc["error"]["details"] | {"code": doc["error"]["code"]}


def expected_plan(path: Path, **kw: Any) -> plan.Plan:
    base: dict[str, Any] = {
        "action": "accept",
        "proposal_id": PID,
        "revision": 1,
        "path": str(path),
        "tier": "ordinary",
        "pre_sha256": sha(PRE),
        "size": len(PRE.encode()),
        "edit_sha256": plan.edit_sha256([("Always run tests.", "Run tests first.")]),
        "post_sha256": sha(POST),
    }
    base.update(kw)
    return plan.Plan(**base)


# --- the plan document (dry run) ------------------------------------------------------------


def test_dry_run_json_is_the_plan_document(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, golden: Golden
) -> None:
    ready(db, target)
    code, out, err = run(capsys, "--json", "accept", "--dry-run", PID)
    assert code == 0, err
    doc = json.loads(out)
    assert_valid(doc, "cli/plan.json")
    assert doc["plan_sha256"] == expected_plan(target).sha256()
    assert doc["plan"] == expected_plan(target).document()
    assert (doc["tier"], doc["needs_allow_sensitive"], doc["yes_allowed"]) == (
        "ordinary", False, True,
    )  # fmt: skip
    assert doc["summary"] == {
        "proposal_id": PID, "revision": 1, "target_path": str(target), "pairs": 1,
        "added_lines": 1, "removed_lines": 1, "changed_ratio": pytest.approx(2 / 6),
        "diff_lines": 8, "new_text_bytes": len("Run tests first."), "risk": "medium",
    }  # fmt: skip
    text = out
    for secret in ("Run tests first.", "Always run tests.", "Because.", "Skipped tests"):
        assert secret not in text  # no model, retro or file text
    golden.check_json("accept_dry_run.json", _normalize(doc, target))


def _normalize(doc: dict[str, Any], target: Path) -> dict[str, Any]:
    """Replace the temporary home so the golden file is stable."""
    raw = json.dumps(doc).replace(str(target.parent), "/H/w/skills").replace(str(target), "X")
    text = json.loads(raw)
    text.pop("plan_sha256")
    text["plan"].pop("target")
    text["plan"].pop("edit_sha256")
    text["plan"].pop("post_sha256")
    return {k: v for k, v in text.items() if k != "plan"} | {"plan_keys": sorted(doc["plan"])}


def test_dry_run_text_prints_the_review_and_summary(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    code, out, _ = run(capsys, "accept", "--dry-run", PID)
    assert code == 0
    assert out.startswith(f"proposal: {PID}\n")
    assert f"plan {expected_plan(target).sha256()[:12]}" in out
    assert f"plan: {expected_plan(target).sha256()}\n" in out
    assert "| Always run tests." in out or "-Always run tests." in out


def test_dry_run_writes_nothing_even_when_a_step_fails(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target, pre_sha256=sha("other"))  # step 5: stale
    before = row(db)
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "stale")
    assert row(db) == before
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_dry_run_does_not_create_the_store(
    capsys: pytest.CaptureFixture[str], isolated_environment: Path
) -> None:
    assert run(capsys, "accept", "--dry-run", PID)[0] == 10
    assert not (isolated_environment / ".local/state/self-improve/state.db").exists()


def test_plan_changes_with_target_edit_tier_and_revision(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    base = json.loads(run(capsys, "--json", "accept", "--dry-run", PID)[1])["plan_sha256"]
    with db.write() as tx:
        tx.execute("UPDATE proposals SET revision = 2 WHERE id = ?", (PID,))
    assert json.loads(run(capsys, "--json", "accept", "--dry-run", PID)[1])["plan_sha256"] != base
    pairs = [{"old": "Always run tests.", "new": "Run the tests first."}]
    post = PRE.replace("Always run tests.", "Run the tests first.")
    with db.write() as tx:
        tx.execute(
            "UPDATE proposals SET revision = 1, replacements = ?, post_sha256 = ? WHERE id = ?",
            (json.dumps(pairs), sha(post), PID),
        )
    assert json.loads(run(capsys, "--json", "accept", "--dry-run", PID)[1])["plan_sha256"] != base


def test_the_tier_is_derived_from_the_path_not_the_stored_tier(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    path = isolated_environment / ".config" / "other" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(PRE)
    path.chmod(0o644)
    ready(db, path, tier="ordinary")  # the row claims ordinary; ~/.config/** is sensitive
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", PID)
    assert code == 0
    doc = json.loads(out)
    assert_valid(doc, "cli/plan.json")
    assert (doc["tier"], doc["needs_allow_sensitive"], doc["yes_allowed"]) == (
        "sensitive", True, False,
    )  # fmt: skip
    assert doc["plan"]["target"]["tier"] == "sensitive"


# --- step 1: flags -----------------------------------------------------------------------------


def test_yes_with_an_auto_actor_is_actor_not_human(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor
) -> None:
    ready(db, target)
    h = expected_plan(target).sha256()
    for actor in (["--actor", "auto:cron"], []):  # the default actor off a terminal is auto
        code, out, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *actor, PID)
        assert (code, error(out)["reason"]) == (20, "actor_not_human")
    assert executor.plans == [] and row(db)["state"] == "ready"


def test_yes_with_allow_sensitive_is_sensitive_not_allowed(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor
) -> None:
    ready(db, target)
    code, out, _ = run(
        capsys, "--json", "accept", "--yes", "--allow-sensitive", "--expect-plan", "a" * 64,
        *HUMAN, PID,
    )  # fmt: skip
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    assert executor.plans == []


def test_the_auto_actor_check_comes_before_everything_else(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(
        capsys, "--json", "accept", "--yes", "--expect-plan", "a" * 64, "--actor", "auto:x", PID
    )
    assert (code, error(out)["reason"]) == (20, "actor_not_human")  # not "not found"


def test_yes_without_expect_plan_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--json", "accept", "--yes", *HUMAN, PID)
    assert (code, error(out)["field"]) == (2, "--expect-plan")


# --- step 10: --yes --expect-plan -------------------------------------------------------------


def test_yes_with_the_exact_plan_proceeds_without_a_terminal(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    faketty.no_terminal(monkeypatch)
    h = expected_plan(target).sha256()
    code, _, err = run(capsys, "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 0, err
    (confirmed,) = executor.plans
    assert confirmed.confirmed_by == "yes"
    assert confirmed.derived.plan_sha256 == h
    assert confirmed.derived.pre == PRE.encode() and confirmed.derived.post == POST.encode()
    assert confirmed.derived.identity.sha256 == sha(PRE)
    assert confirmed.actor == "human:tester" and confirmed.lease.object_id == PID


def test_yes_with_a_wrong_plan_is_plan_mismatch_with_the_current_hash(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor
) -> None:
    ready(db, target)
    code, out, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", "0" * 64, *HUMAN, PID)
    d = error(out)
    assert (code, d["reason"]) == (20, "plan_mismatch")
    assert d["plan_sha256"] == expected_plan(target).sha256()
    assert executor.plans == [] and row(db)["state"] == "ready"


def test_expect_plan_is_enforced_on_the_terminal_path_too(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    tty = faketty.install(monkeypatch, "y\n")
    code, out, _ = run(capsys, "--json", "accept", "--expect-plan", "0" * 64, PID)
    assert (code, error(out)["reason"]) == (20, "plan_mismatch")
    assert tty.reads == 0 and executor.plans == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.write_text(PRE + "x\n"),  # the target changed after the plan was computed
    ],
)
def test_a_plan_computed_for_other_bytes_never_confirms(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    mutate: Callable[[Path], None],
) -> None:
    ready(db, target)
    h = expected_plan(target).sha256()
    mutate(target)
    code, out, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 20 and error(out)["reason"] == "stale"
    assert executor.plans == []


# --- the confirmation --------------------------------------------------------------------------


def test_the_terminal_gets_the_review_and_the_prompt_and_stdout_gets_nothing(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
    golden: Golden,
) -> None:
    ready(db, target)
    tty = faketty.install(monkeypatch, "y\n")
    code, out, err = run(capsys, "accept", PID)
    assert code == 0, err
    assert out == ""
    h = expected_plan(target).sha256()
    summary = f"tier ordinary; +1 -1; warnings: none; plan {h[:12]}\n"
    assert summary in tty.text and tty.text.endswith("anything else declines: ")
    assert tty.text.startswith(f"proposal: {PID}\n")
    assert (executor.plans[0].confirmed_by, executor.plans[0].allow_sensitive) == ("tty", False)
    shown = tty.text.replace(str(target), "/H/w/skills/SKILL.md").replace(h, "<PLAN>")
    golden.check("accept_confirmation.txt", shown.replace(h[:12], "<PLAN12>"))


def test_no_terminal_exits_13_with_the_plan_hash(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    faketty.no_terminal(monkeypatch)
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["code"], d["reason"]) == (13, "needs_human", "needs_human")
    assert d["plan_sha256"] == expected_plan(target).sha256()
    assert executor.plans == [] and row(db)["state"] == "ready"
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_a_background_job_exits_13(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    faketty.background(monkeypatch)
    assert run(capsys, "accept", PID)[0] == 13
    assert executor.plans == []


@pytest.mark.parametrize("answer", ["", "n\n", "yes\n", "Y\n", "y"])
def test_anything_but_y_declines_and_writes_nothing(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    ready(db, target)
    faketty.install(monkeypatch, answer)
    before = row(db)
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "declined")
    assert executor.plans == [] and row(db) == before
    assert target.read_text() == PRE
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_stdin_and_the_environment_never_confirm(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    monkeypatch.setenv("SELF_IMPROVE_YES", "y")
    faketty.no_terminal(monkeypatch)  # standard input is a tripwire here
    assert run(capsys, "accept", PID)[0] == 13


def test_no_lease_is_held_while_the_person_decides(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    tty = faketty.install(monkeypatch, "y\n")
    seen: list[int] = []
    original = tty.readline

    def spy(limit: int = -1) -> str:
        seen.append(db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0])
        return original(limit)

    monkeypatch.setattr(tty, "readline", spy)
    assert run(capsys, "accept", PID)[0] == 0
    assert seen == [0]
    assert executor.live_lease_during == [True]
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0  # released after


# --- sensitive tier ----------------------------------------------------------------------------


@pytest.fixture
def sensitive(isolated_environment: Path, db: store.Store) -> Path:
    path = isolated_environment / ".config" / "other" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(PRE)
    path.chmod(0o644)
    ready(db, path, tier="sensitive")
    return path


def test_sensitive_needs_allow_sensitive_and_never_yes(
    capsys: pytest.CaptureFixture[str], sensitive: Path, executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    tty = faketty.install(monkeypatch, "y\n")
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    h = json.loads(run(capsys, "--json", "accept", "--dry-run", PID)[1])["plan_sha256"]
    code, out, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    assert tty.reads == 0 and executor.plans == []


def test_sensitive_with_allow_sensitive_on_the_terminal_proceeds(
    capsys: pytest.CaptureFixture[str], sensitive: Path, executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    tty = faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", "--allow-sensitive", PID)[0] == 0
    assert "tier sensitive;" in tty.text and "SENSITIVE" in tty.text
    assert executor.plans[0].allow_sensitive and executor.plans[0].derived.tier == "sensitive"


# --- the Accept order table: accept ------------------------------------------------------------


def test_state_table(capsys: pytest.CaptureFixture[str], db: store.Store, target: Path) -> None:
    for i, state in enumerate(("failed", "rejected", "unresolved", "stale", "no_change")):
        put(
            db,
            f"sp-bbbbbbb{'abcde'[i]}",
            state,
            **({"reason": "user"} if state == "rejected" else {}),
        )
        code, out, _ = run(capsys, "--json", "accept", "--dry-run", f"sp-bbbbbbb{'abcde'[i]}")
        d = error(out)
        assert (code, d["reason"], d["state"], d["expected"]) == (20, "not_ready", state, ["ready"])
    applied(db, target, "sp-cccccccc")
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", "sp-cccccccc")
    assert (code, error(out)["code"], error(out)["state"]) == (10, "not_found", "applied")
    applied(db, target, "sp-dddddddd", "undone")
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", "sp-dddddddd")
    assert (code, error(out)["state"]) == (10, "undone")


def test_a_live_lease_or_an_applies_row_is_already_running(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor
) -> None:
    ready(db, target)
    from self_improve import leases

    lease = leases.acquire(db, PID)
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "already_running")
    leases.release(db, lease)
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, parent,"
            " pre_sha256, post_sha256, audit_offset, created_at) VALUES"
            " ('at-x', ?, 'accept', '/x', '/', ?, ?, 0, ?)",
            (PID, sha(PRE), sha(POST), store.format_ts(NOW)),
        )
    code, out, _ = run(capsys, "--json", "accept", PID, "--yes", "--expect-plan", "a" * 64, *HUMAN)
    assert (code, error(out)["reason"]) == (20, "already_running")
    assert executor.plans == [] and row(db)["state"] == "ready"


def test_missing_target_is_stale_and_recorded(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor
) -> None:
    ready(db, target)
    target.unlink()
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "stale")
    assert row(db)["state"] == "stale" and executor.plans == []


def test_a_target_that_is_not_regular_is_stale(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    target.unlink()
    target.mkdir()
    assert run(capsys, "accept", PID)[0] == 20
    assert row(db)["state"] == "stale"


def test_a_changed_hash_is_stale_and_recorded(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    target.write_text(PRE + "more\n")
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "stale")
    r = row(db)
    assert (r["state"], r["plan_sha256"]) == ("stale", None)


def test_a_symlink_target_is_refused_and_recorded(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    real = target.with_name("real.md")
    target.rename(real)
    target.symlink_to(real)
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["reason"], d["rule"]) == (20, "refused_target", "symlink")
    r = row(db)
    assert (r["state"], r["reason"], r["tier"]) == ("refused", "refused_target", "refused")
    assert json.loads(r["refusal"])["rule"] == "symlink"


def test_a_refused_tier_path_is_refused_and_never_opened(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    isolated_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = isolated_environment / ".ssh" / "SKILL.md"
    secret.parent.mkdir()
    secret.write_text(PRE)
    secret.chmod(0o644)
    ready(db, secret)
    opened: list[str] = []
    from self_improve import targets

    real = targets.safe_open
    monkeypatch.setattr(
        targets, "safe_open", lambda path, **kw: (opened.append(path), real(path, **kw))[1]
    )
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["rule"]) == (20, "ssh_dir")
    assert opened == [] and row(db)["state"] == "refused"


def test_a_secret_in_the_target_is_refused(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    text = PRE + "token ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8\n"
    target.write_text(text)
    post = text.replace("Always run tests.", "Run tests first.")
    ready(db, target, pre_sha256=sha(text), post_sha256=sha(post))
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["rule"]) == (20, "contains_secret")
    assert row(db)["state"] == "refused"


def test_a_secret_in_the_new_text_fails_the_integrity_rules(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    new = "key ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    pairs = [{"old": "Always run tests.", "new": new}]
    post = PRE.replace("Always run tests.", new)
    ready(db, target, replacements=json.dumps(pairs), post_sha256=sha(post))
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["reason"], d["rule"]) == (12, "invalid_edit", "contains_secret")
    r = row(db)
    assert (r["state"], r["reason"]) == ("failed", "invalid_edit")


def test_pairs_that_do_not_apply_fail_the_proposal(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target, replacements=json.dumps([{"old": "not there", "new": "x"}]))
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["reason"], d["rule"]) == (12, "invalid_edit", "old_not_found")
    assert row(db)["state"] == "failed"


def test_post_mismatch_fails_the_proposal(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target, post_sha256=sha("something else"))
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["rule"]) == (12, "post_mismatch")
    assert row(db)["state"] == "failed"


def test_a_diff_over_the_display_limit_is_too_large_and_changes_nothing(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    isolated_environment: Path,
) -> None:
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir()
    cfg.chmod(0o700)
    (cfg / "config.yaml").write_text("display: {max_lines: 3}\n")
    (cfg / "config.yaml").chmod(0o600)
    ready(db, target)
    before = row(db)
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "too_large")
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "too_large")
    assert row(db) == before


def test_a_hunk_line_over_2000_bytes_is_too_large(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    long = "L" * 2100
    pre = PRE + long + "\n"
    target.write_text(pre)
    post = pre.replace("Always run tests.", "Run tests first.")
    ready(db, target, pre_sha256=sha(pre), post_sha256=sha(post),
          replacements=json.dumps([{"old": "Done.", "new": "Done!"}]))  # fmt: skip
    with db.write() as tx:
        tx.execute(
            "UPDATE proposals SET post_sha256 = ? WHERE id = ?",
            (sha(pre.replace("Done.", "Done!")), PID),
        )
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "too_large")


def test_a_config_sourced_proposal_needs_its_entry(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor
) -> None:
    ready(db, target, source="config")
    code, out, _ = run(capsys, "--json", "accept", "--dry-run", PID)
    d = error(out)
    assert (code, d["reason"], d["rule"]) == (20, "refused_target", "target_unconfigured")
    assert row(db)["state"] == "ready"  # a dry run writes nothing
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["rule"]) == (20, "target_unconfigured")
    r = row(db)
    assert (r["state"], r["reason"]) == ("refused", "refused_target")


def test_a_config_sourced_proposal_with_its_entry_proceeds(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    isolated_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir()
    cfg.chmod(0o700)
    (cfg / "config.yaml").write_text(
        f"targets:\n  - path: {target}\n    class: skill\n    name: demo\n"
    )
    (cfg / "config.yaml").chmod(0o600)
    ready(db, target, source="config")
    faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", PID)[0] == 0
    assert executor.plans[0].derived.source == "config"


def test_the_retro_and_the_siblings_are_never_called(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    fake_script: FakeScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", PID)[0] == 0
    assert run(capsys, "accept", "--dry-run", PID)[0] == 0
    assert fake_script.calls("session-audit") == [] and fake_script.calls("claude-session") == []


def test_one_parse_budget_per_command(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    made: list[parse.ParseBudget] = []
    real = parse.ParseBudget

    def counting(*a: Any, **k: Any) -> parse.ParseBudget:
        made.append(real(*a, **k))
        return made[-1]

    monkeypatch.setattr(parse, "ParseBudget", counting)
    faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", PID)[0] == 0  # steps 4 to 6 run twice (step 12)
    assert len(made) == 1


# --- step 12: nothing changes between the confirmation and the write --------------------------


class Meddling(faketty.FakeTty):
    """A terminal whose person 'takes a while': ``act`` runs while the prompt is open."""

    def __init__(self, act: Callable[[], object], answer: str = "y\n") -> None:
        super().__init__([answer])
        self.act = act

    def readline(self, limit: int = -1) -> str:
        self.act()
        return super().readline(limit)


def meddle(monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]) -> None:
    tty = Meddling(act)
    monkeypatch.setattr(gateway, "open_foreground_tty", lambda: tty)


def test_a_target_edited_during_the_prompt_is_stale_and_never_written(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    meddle(monkeypatch, lambda: target.write_text(PRE + "sneaky\n"))
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "stale")
    assert executor.plans == [] and row(db)["state"] == "stale"
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_a_file_swapped_for_an_identical_copy_is_stale(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def swap() -> None:
        other = target.with_name("copy.tmp")
        other.write_text(PRE)
        other.chmod(0o644)
        os.replace(other, target)  # same bytes, new inode

    meddle(monkeypatch, swap)
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "stale")
    assert executor.plans == []


def test_a_mode_change_during_the_prompt_is_stale(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    meddle(monkeypatch, lambda: target.chmod(0o664))
    assert run(capsys, "accept", PID)[0] == 20
    assert executor.plans == []


def test_a_revision_change_during_the_prompt_is_not_ready(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def revise() -> None:
        with db.write() as tx:
            tx.execute("UPDATE proposals SET revision = 2 WHERE id = ?", (PID,))

    meddle(monkeypatch, revise)
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "not_ready")
    assert executor.plans == []


def test_a_proposal_that_left_ready_during_the_prompt_is_not_ready(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def reject() -> None:
        with db.write() as tx:
            tx.execute(
                "UPDATE proposals SET state = 'rejected', reason = 'user', plan_sha256 = NULL,"
                " finished_at = ? WHERE id = ?",
                (store.format_ts(NOW), PID),
            )

    meddle(monkeypatch, reject)
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["reason"], d["state"]) == (20, "not_ready", "rejected")
    assert executor.plans == []


def test_a_changed_edit_during_the_prompt_is_plan_mismatch(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    pairs = [{"old": "Always run tests.", "new": "Run the tests first."}]
    post = PRE.replace("Always run tests.", "Run the tests first.")

    def revise() -> None:
        with db.write() as tx:
            tx.execute(
                "UPDATE proposals SET replacements = ?, post_sha256 = ? WHERE id = ?",
                (json.dumps(pairs), sha(post), PID),
            )

    meddle(monkeypatch, revise)
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) == (20, "plan_mismatch")
    assert executor.plans == []


def _write_config(isolated_environment: Path, text: str) -> None:
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir(exist_ok=True)
    cfg.chmod(0o700)
    (cfg / "config.yaml").write_text(text)
    (cfg / "config.yaml").chmod(0o600)


def test_a_changed_display_limit_during_the_prompt_never_confirms(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
    isolated_environment: Path,
) -> None:
    ready(db, target)
    # step 12 loads the config again: the limit in force at the write is the limit applied
    meddle(monkeypatch, lambda: _write_config(isolated_environment, "display: {max_lines: 3}\n"))
    code, out, _ = run(capsys, "--json", "accept", PID)
    assert (code, error(out)["reason"]) in {(20, "too_large"), (20, "plan_mismatch")}
    assert executor.plans == []


def test_a_target_removed_from_the_config_during_the_prompt_is_refused(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
    isolated_environment: Path,
) -> None:
    _write_config(
        isolated_environment, f"targets:\n  - path: {target}\n    class: skill\n    name: demo\n"
    )
    ready(db, target, source="config")
    meddle(monkeypatch, lambda: _write_config(isolated_environment, "display: {max_lines: 80}\n"))
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["reason"], d["rule"]) == (20, "refused_target", "target_unconfigured")
    assert executor.plans == [] and row(db)["state"] == "refused"
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_an_applies_row_created_during_the_prompt_is_not_ready(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def intent() -> None:
        with db.write() as tx:
            tx.execute(
                "INSERT INTO applies (attempt_id, proposal_id, action, target_path, parent,"
                " pre_sha256, post_sha256, audit_offset, created_at) VALUES"
                " ('at-x', ?, 'accept', '/x', '/', ?, ?, 0, ?)",
                (PID, sha(PRE), sha(POST), store.format_ts(NOW)),
            )

    meddle(monkeypatch, intent)
    code, out, _ = run(capsys, "--json", "accept", PID)
    d = error(out)
    assert (code, d["reason"], d["state"], d["expected"]) == (20, "not_ready", "ready", ["ready"])
    assert executor.plans == []


def test_an_interrupt_right_after_the_lease_is_taken_releases_it(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    ready(db, target)
    faketty.install(monkeypatch, "y\n")

    def interrupted(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(contextlib.ExitStack, "callback", interrupted)
    assert cli.main(["accept", PID]) != 0  # the interrupt ends the command
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    assert executor.plans == []


def test_the_held_lock_and_lease_exclude_a_second_accept(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    seen: list[int] = []

    def inner(_confirmed: applyflow.ConfirmedPlan, _inv: Any) -> int:
        seen.append(run(capsys, "accept", "--dry-run", PID)[0])  # the lease is live now
        return 0

    monkeypatch.setattr(cmd_accept, "execute", inner)
    faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", PID)[0] == 0
    assert seen == [20]


def test_the_default_executor_writes_nothing_and_releases_everything(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    ready(db, target)
    faketty.install(monkeypatch, "y\n")
    code, _, err = run(capsys, "accept", PID)
    assert code == 1 and "#34" in err  # the write sequence is not implemented yet
    assert target.read_text() == PRE and row(db)["state"] == "ready"
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# --- undo --------------------------------------------------------------------------------------


@pytest.fixture
def applied_target(db: store.Store, target: Path) -> Path:
    target.write_text(POST)
    applied(db, target)
    backup(db)
    return target


def undo_plan(path: Path) -> plan.Plan:
    return plan.Plan(
        action="undo",
        proposal_id=PID,
        revision=1,
        path=str(path),
        tier="ordinary",
        pre_sha256=sha(POST),
        size=len(POST.encode()),
        edit_sha256=None,
        post_sha256=sha(PRE),
    )


def test_undo_dry_run_plan(
    capsys: pytest.CaptureFixture[str], applied_target: Path, golden: Golden
) -> None:
    code, out, err = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 0, err
    doc = json.loads(out)
    assert_valid(doc, "cli/plan.json")
    assert doc["plan"] == undo_plan(applied_target).document()
    assert doc["plan_sha256"] == undo_plan(applied_target).sha256()
    assert doc["plan"]["edit_sha256"] is None
    assert doc["summary"]["added_lines"] == 1 and doc["summary"]["removed_lines"] == 1
    assert "Run tests first." not in out


def test_undo_confirmation_shows_the_reverse_diff(
    capsys: pytest.CaptureFixture[str],
    applied_target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tty = faketty.install(monkeypatch, "y\n")
    code, _, err = run(capsys, "undo", PID)
    assert code == 0, err
    assert "state: applied" in tty.text
    assert "| -Run tests first.\n| +Always run tests.\n" in tty.text
    (confirmed,) = executor.plans
    assert confirmed.derived.pre == POST.encode() and confirmed.derived.post == PRE.encode()
    assert confirmed.derived.plan_sha256 == undo_plan(applied_target).sha256()


def test_undo_of_a_deletion_shows_the_text_coming_back(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    pairs = [{"old": "Keep notes short.\n", "new": ""}]
    post = PRE.replace("Keep notes short.\n", "")
    target.write_text(post)
    applied(db, target, replacements=json.dumps(pairs), post_sha256=sha(post))
    backup(db)
    tty = faketty.install(monkeypatch, "y\n")
    assert run(capsys, "undo", PID)[0] == 0
    assert "| +Keep notes short.\n" in tty.text and executor.plans


def test_undo_target_changed_leaves_everything(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, executor: Executor
) -> None:
    applied_target.write_text(POST + "edited since\n")
    before = row(db)
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "target_changed")
    assert row(db) == before and executor.plans == []


def test_undo_missing_target_is_target_changed(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied_target.unlink()
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "target_changed")
    assert row(db)["state"] == "applied"


def test_undo_backup_expired_and_corrupt(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    path = db.path.parent / "backups" / PID / "pre"
    path.write_bytes((PRE.replace("Done", "Dope")).encode())  # one changed byte
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "backup_corrupt")
    path.unlink()
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "backup_expired")
    path.symlink_to(applied_target)
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "backup_corrupt")
    assert row(db)["state"] == "applied"


def test_undo_states(capsys: pytest.CaptureFixture[str], db: store.Store, target: Path) -> None:
    applied(db, target, "sp-bbbbbbbb", "undone")
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", "sp-bbbbbbbb")
    assert (code, error(out)["code"], error(out)["state"]) == (10, "not_found", "undone")
    ready(db, target, "sp-cccccccc")
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", "sp-cccccccc")
    d = error(out)
    assert (code, d["reason"], d["expected"]) == (20, "not_ready", ["applied"])


def test_undo_refused_target_leaves_the_proposal(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied_target.chmod(0o444)  # target_readonly
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["rule"]) == (20, "target_readonly")
    assert row(db)["state"] == "applied"


def test_undo_a_target_replaced_during_the_prompt_is_target_changed(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meddle(monkeypatch, lambda: applied_target.write_text(POST + "x\n"))
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "target_changed")
    assert executor.plans == [] and row(db)["state"] == "applied"


def test_undo_never_needs_the_config_entry(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    target.write_text(POST)
    applied(db, target, source="config")  # the entry is gone: undo is structural only
    backup(db)
    faketty.install(monkeypatch, "y\n")
    assert run(capsys, "undo", PID)[0] == 0


def test_undo_yes_rules(
    capsys: pytest.CaptureFixture[str], applied_target: Path, executor: Executor
) -> None:
    h = undo_plan(applied_target).sha256()
    code, out, _ = run(
        capsys, "--json", "undo", "--yes", "--expect-plan", h, "--actor", "auto:x", PID
    )
    assert (code, error(out)["reason"]) == (20, "actor_not_human")
    code, out, _ = run(
        capsys, "--json", "undo", "--yes", "--allow-sensitive", "--expect-plan", h, *HUMAN, PID
    )
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    code, out, _ = run(capsys, "--json", "undo", "--yes", "--expect-plan", "0" * 64, *HUMAN, PID)
    assert (code, error(out)["reason"]) == (20, "plan_mismatch")
    assert run(capsys, "undo", "--yes", "--expect-plan", h, *HUMAN, PID)[0] == 0
    assert executor.plans[0].confirmed_by == "yes"


def test_undo_ignores_the_content_checks_of_the_current_file(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, executor: Executor
) -> None:
    # step 4 is structural only: a current file that fails a content check is simply not the
    # stored post-image, so the hash compare says target_changed
    for content in (b"a\r\nb\nc\n", b"\xff\xfe bad utf-8\n", b"x" * 300_000):
        applied_target.write_bytes(content)
        code, out, _ = run(capsys, "--json", "undo", PID)
        assert (code, error(out)["reason"]) == (20, "target_changed"), content[:8]
    assert row(db)["state"] == "applied" and executor.plans == []


def test_undo_never_decodes_before_the_hash_matches(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = b"\xff\xfe not utf-8\n"  # the stored post-image itself is not decodable
    target.write_bytes(post)
    applied(db, target, post_sha256=sha(post))
    backup(db)
    faketty.install(monkeypatch, "y\n")
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["rule"]) == (20, "not_utf8")
    assert row(db)["state"] == "applied" and executor.plans == []


def test_undo_with_a_live_lease_or_an_applies_row_is_already_running(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, executor: Executor
) -> None:
    from self_improve import leases

    lease = leases.acquire(db, PID)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "already_running")
    leases.release(db, lease)
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, parent,"
            " pre_sha256, post_sha256, audit_offset, created_at) VALUES"
            " ('at-x', ?, 'undo', '/x', '/', ?, ?, 0, ?)",
            (PID, sha(POST), sha(PRE), store.format_ts(NOW)),
        )
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "already_running")
    assert executor.plans == [] and row(db)["state"] == "applied"


def test_undo_of_a_refused_tier_path_is_refused_and_never_opened(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    isolated_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from self_improve import targets

    secret = isolated_environment / ".ssh" / "SKILL.md"
    secret.parent.mkdir()
    secret.write_text(POST)
    secret.chmod(0o644)
    applied(db, secret)
    backup(db)
    opened: list[str] = []
    real = targets.safe_open
    monkeypatch.setattr(
        targets, "safe_open", lambda path, **kw: (opened.append(path), real(path, **kw))[1]
    )
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["rule"]) == (20, "ssh_dir")
    assert opened == [] and row(db)["state"] == "applied"


def test_undo_with_a_diff_over_the_display_limit_is_too_large(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    executor: Executor,
    isolated_environment: Path,
) -> None:
    _write_config(isolated_environment, "display: {max_lines: 3}\n")
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "too_large")
    assert row(db)["state"] == "applied" and executor.plans == []


@pytest.fixture
def sensitive_applied(db: store.Store, isolated_environment: Path) -> Path:
    path = isolated_environment / ".config" / "other" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(POST)
    path.chmod(0o644)
    applied(db, path)
    backup(db)
    return path


def test_undo_of_a_sensitive_target_needs_allow_sensitive_and_a_terminal(
    capsys: pytest.CaptureFixture[str],
    sensitive_applied: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, _ = run(capsys, "--json", "undo", PID)
    d = error(out)
    assert (code, d["reason"], len(d["plan_sha256"])) == (20, "sensitive_not_allowed", 64)
    tty = faketty.install(monkeypatch, "y\n")
    assert run(capsys, "undo", "--allow-sensitive", PID)[0] == 0
    assert "SENSITIVE" in tty.text
    assert executor.plans[0].allow_sensitive and executor.plans[0].confirmed_by == "tty"


def test_undo_yes_is_never_allowed_for_a_sensitive_target(
    capsys: pytest.CaptureFixture[str], sensitive_applied: Path, executor: Executor
) -> None:
    code, out, _ = run(capsys, "--json", "undo", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    assert executor.plans == []


def test_undo_a_proposal_that_changed_state_during_the_prompt_is_not_ready(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def finish() -> None:
        with db.write() as tx:
            tx.execute("UPDATE proposals SET state = 'undone' WHERE id = ?", (PID,))

    meddle(monkeypatch, finish)
    code, out, _ = run(capsys, "--json", "undo", PID)
    d = error(out)
    assert (code, d["reason"], d["state"]) == (20, "not_ready", "undone")
    assert d["expected"] == ["applied"]
    assert executor.plans == []


def test_undo_with_a_symlinked_backup_directory_is_backup_corrupt(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, tmp_path: Path
) -> None:
    real = db.path.parent / "backups" / PID
    elsewhere = tmp_path / "elsewhere"
    real.rename(elsewhere)
    real.symlink_to(elsewhere, target_is_directory=True)
    code, out, _ = run(capsys, "--json", "undo", PID)
    assert (code, error(out)["reason"]) == (20, "backup_corrupt")
    assert row(db)["state"] == "applied"


@pytest.mark.parametrize(
    ("pairs", "current"),
    [
        ([{"old": "Always run tests.", "new": "Other."}], POST),  # pairs do not give the text
        ([{"old": "e", "new": "E"}], PRE.replace("e", "E", 1)),  # old is not unique in the copy
        (
            [{"old": "Always run tests.", "new": "A"}, {"old": "run tests", "new": "B"}],
            POST,
        ),  # overlapping spans
    ],
)
def test_undo_pairs_that_do_not_reproduce_the_text_are_a_corrupt_store(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
    pairs: list[dict[str, str]],
    current: str,
) -> None:
    target.write_text(current)
    applied(db, target, replacements=json.dumps(pairs), post_sha256=sha(current))
    backup(db)
    faketty.install(monkeypatch, "y\n")
    code, _, _ = run(capsys, "undo", PID)
    assert code == 12
    assert row(db)["state"] == "applied" and executor.plans == []


@pytest.mark.parametrize("revision", [0, 1001])
def test_a_tampered_revision_is_a_corrupt_store(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, revision: int
) -> None:
    ready(db, target, revision=revision)
    assert run(capsys, "accept", "--dry-run", PID)[0] == 12
    target.write_text(POST)
    applied(db, target, "sp-bbbbbbbb", revision=revision)
    backup(db, pid="sp-bbbbbbbb")
    assert run(capsys, "undo", "--dry-run", "sp-bbbbbbbb")[0] == 12


# --- store safety -----------------------------------------------------------------------------


def test_the_proposal_row_is_validated_fail_closed(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET replacements = ? WHERE id = ?", ('"nope"', PID))
    code, _, _ = run(capsys, "accept", "--dry-run", PID)
    assert code == 12


def test_row_helper_sanity(db: store.Store, target: Path) -> None:
    ready(db, target)
    assert isinstance(db.conn, sqlite3.Connection) and row(db)["state"] == "ready"


@pytest.mark.parametrize(
    "pairs",
    [
        [("b\nc\n", "B\nC\nD\n")],
        [("a\n", "A1\nA2\n"), ("h\n", "H\n")],
        [("e\n", "X\n"), ("f\n", "Y\n"), ("l\n", "L\n")],
    ],
)
def test_the_undo_diff_is_the_true_reverse_diff(pairs: list[tuple[str, str]]) -> None:
    from self_improve import edit, hunks

    pre = "".join(f"{c}\n" for c in "abcdefghijkl")
    spans = []
    for old, new in sorted(pairs, key=lambda x: pre.index(x[0])):
        start = pre.index(old)
        spans.append(edit.Span(start, start + len(old), new))
    post = pre
    for sp in reversed(spans):
        post = post[: sp.start] + sp.new + post[sp.end :]
    forward = hunks.diff_spans(pre, spans)
    reverse, delta = [], 0
    for sp in spans:
        old = pre[sp.start : sp.end]
        reverse.append(edit.Span(sp.start + delta, sp.start + delta + len(sp.new), old))
        delta += len(sp.new) - len(old)
    direct = hunks.diff_spans(post, reverse)
    assert applyflow._invert(forward, post) == direct  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("pre", "pairs"),
    [
        ("a\nb\nc", [("c", "C")]),  # final line without a newline
        ("a\nb\nc", [("b\nc", "B")]),  # ... deleted into a final line without one
        ("a\r\nb\r\nc\r\n", [("b\r\n", "B1\r\nB2\r\n")]),  # CRLF
        ("alpha\nbeta\ngamma\n", [("ph", "PH"), ("mm", "MM")]),  # partial lines
        ("a\nb\nc\n", [("b\n", "b\nx\n")]),  # an insertion
        (
            "".join(f"{c}\n" for c in "abcdefghijklmnopqrstuvwxyz"),
            [("b\n", "B\n"), ("d\n", "D\n"), ("x\n", "X\n")],
        ),  # close changes merge into one hunk, a far one stays apart
    ],
)
def test_the_inverted_diff_equals_the_direct_diff_of_the_reverse_edit(
    pre: str, pairs: list[tuple[str, str]]
) -> None:
    from self_improve import edit, hunks

    spans = []
    for old, new in sorted(pairs, key=lambda x: pre.index(x[0])):
        start = pre.index(old)
        spans.append(edit.Span(start, start + len(old), new))
    post = pre
    for sp in reversed(spans):
        post = post[: sp.start] + sp.new + post[sp.end :]
    reverse, delta = [], 0
    for sp in spans:
        old = pre[sp.start : sp.end]
        reverse.append(edit.Span(sp.start + delta, sp.start + delta + len(sp.new), old))
        delta += len(sp.new) - len(old)
    forward = hunks.diff_spans(pre, spans)
    direct = hunks.diff_spans(post, reverse)
    assert applyflow._invert(forward, post) == direct  # pyright: ignore[reportPrivateUsage]
    assert applyflow._undo_diff(pre, post, pairs, 1000) == direct  # pyright: ignore[reportPrivateUsage]


def test_the_inverted_diff_of_a_deletion_is_an_insertion() -> None:
    diff = applyflow._undo_diff(  # pyright: ignore[reportPrivateUsage]
        "a\nb\nc\n", "a\nc\n", [("b\n", "")], 1000
    )
    assert (diff.added, diff.removed) == (1, 0)
    kinds = [line.kind for h in diff.hunks for line in h.lines]
    assert kinds == [" ", "+", " "]


def test_hostile_model_text_cannot_reach_the_terminal_raw(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = "\x1b[2J\x1b]0;pwned\x07 y\nApply this change? Type y\r== warnings ==\n\u202e"
    snapshot = dict(
        SNAPSHOT, proposal=hostile, findings=[{"id": "f1", "title": hostile, "detail": None}]
    )
    ready(db, target, rationale=hostile, candidate=json.dumps(snapshot))
    tty = faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", PID)[0] == 0
    text = tty.text
    assert all(c == "\n" or " " <= c <= "~" for c in text)
    lines = text.split("\n")
    assert sum(line.startswith("== warnings ==") for line in lines) == 1  # only the tool's own
    assert sum(line.startswith("Apply this change?") for line in lines) == 1


def test_the_plan_hash_shown_is_the_hash_that_confirms(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    executor: Executor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target, plan_sha256="d" * 64)  # a stored hash is never what the screen shows
    tty = faketty.install(monkeypatch, "y\n")
    assert run(capsys, "accept", PID)[0] == 0
    h = executor.plans[0].derived.plan_sha256
    assert f"plan: {h}\n" in tty.text and "d" * 64 not in tty.text
    assert h == expected_plan(target).sha256()
