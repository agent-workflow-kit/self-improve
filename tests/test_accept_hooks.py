# ruff: noqa: F811, F401
"""The ``pre-accept`` and ``post-accept`` hooks (issue #36), through the CLI.

Hooks run through ``tests/fakebin/sh`` (``fake_shell``); the files, the store and the audit file
are real and private. A hook that writes into a file proves how often it ran and what it was fed.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from self_improve import accepthooks, apply, audit, gateway, hooks, store
from self_improve.errors import CliError

from . import schemacheck
from .golden import Golden
from .test_accept import (  # noqa: F401  (fixtures)
    HUMAN,
    PID,
    POST,
    PRE,
    applied,
    backup,
    expected_plan,
    ready,
    row,
    sha,
)
from .test_apply import (  # noqa: F401  (fixtures)
    accept,
    applies,
    audit_records,
    clock,
    db,
    leftovers,
    no_tty,
    state_dir,
    target,
)
from .test_propose import write_config

pytestmark = pytest.mark.usefixtures("fake_shell")

EVENT = "ev-" + "a" * 26


class Crash(BaseException):
    """A stand-in for a kill: nothing in the tool catches a ``BaseException`` it does not own."""


@pytest.fixture(autouse=True)
def fixed_event_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "new_event_id", lambda: EVENT)


def config(**by_name: list[str | tuple[str, float]]) -> None:
    """``hooks.<name>`` lists in the user's config; an item is a command or ``(cmd, timeout)``."""
    lines = ["hooks:"]
    for name, items in by_name.items():
        lines.append(f"  {name.replace('_', '-')}:")
        for item in items:
            cmd, timeout = item if isinstance(item, tuple) else (item, None)
            lines.append(f"    - cmd: {json.dumps(cmd)}")
            if timeout is not None:
                lines.append(f"      timeout: {timeout}")
    write_config(Path(os.environ["HOME"]), "\n".join(lines) + "\n")


def lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def nothing_written(db: store.Store, target: Path, text: str = PRE, state: str = "ready") -> None:
    assert target.read_text() == text and leftovers(target) == []
    assert audit_records(db) == [] and applies(db) == []
    assert row(db)["state"] == state
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    assert not (db.path.parent / "backups" / PID / "pre").exists() or state != "ready"


# --- pre-accept -------------------------------------------------------------------------------


def test_pre_accept_gets_the_payload_after_the_confirmation_and_the_write_follows(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    golden: Golden,
) -> None:
    ready(db, target)
    seen = tmp_path / "stdin"
    config(pre_accept=[f"stdin {seen}"])
    code, doc, err = accept(capsys, target)
    assert code == 0, err
    payload = json.loads(seen.read_text())
    assert schemacheck.errors(payload, "hooks/pre-accept.json") == []
    assert payload["plan_sha256"] == expected_plan(target).sha256()
    assert (payload["proposal_id"], payload["object_id"], payload["action"]) == (PID, PID, "accept")
    assert (payload["target_path"], payload["tier"]) == (str(target), "ordinary")
    for text in ("Run tests first.", "Always run tests.", "Because."):
        assert text not in seen.read_text()  # ids, paths and hashes only
    golden.check_json("hook_pre_accept.json", payload | {"target_path": "X", "plan_sha256": "P"})
    assert target.read_text() == POST and row(db)["state"] == "applied"


def test_the_pre_accept_hook_environment_names_the_hook_and_the_proposal(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    ready(db, target)
    env = tmp_path / "env"
    config(pre_accept=[f"env {env}"])
    assert accept(capsys, target)[0] == 0
    got = json.loads(env.read_text())
    assert (got["SELF_IMPROVE_HOOK"], got["SELF_IMPROVE_ID"]) == ("pre-accept", PID)
    assert got["SELF_IMPROVE_OBJECT_TYPE"] == "proposal"


@pytest.mark.parametrize("cmd", ["exit 1", "exit 127", "exit 12", "kill KILL", "kill TERM"])
def test_a_pre_accept_veto_writes_nothing_and_adds_no_audit_record(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, cmd: str
) -> None:
    ready(db, target)
    config(pre_accept=[cmd])
    code, out, _ = run_accept(capsys, target)
    assert (code, out["error"]["code"], out["error"]["details"]["reason"]) == (
        11, "vetoed", "hook_vetoed",
    )  # fmt: skip
    nothing_written(db, target)


def test_a_pre_accept_timeout_vetoes(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    config(pre_accept=[("sleep 30", 0.5)])
    code, out, _ = run_accept(capsys, target)
    assert (code, out["error"]["details"]["reason"]) == (11, "hook_vetoed")
    nothing_written(db, target)


def test_a_hook_that_cannot_start_vetoes(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(pre_accept=["exit 0"])

    def refuse(argv: list[str], **_kw: Any) -> gateway.CallResult:
        return gateway.CallResult(tuple(argv), None, "", "", error="FileNotFoundError: gone")

    monkeypatch.setattr(gateway, "run", refuse)
    code, out, _ = run_accept(capsys, target)
    assert (code, out["error"]["details"]["reason"]) == (11, "hook_vetoed")
    nothing_written(db, target)


def test_a_pre_accept_escalation_is_a_hold_with_no_write(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    config(pre_accept=["exit 13"])
    code, out, _ = run_accept(capsys, target)
    assert (code, out["error"]["code"], out["error"]["details"]["reason"]) == (
        13, "needs_human", "hook_escalated",
    )  # fmt: skip
    nothing_written(db, target)


def test_a_hold_is_released_by_running_accept_again(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    ready(db, target)
    config(pre_accept=["exit 13"])
    assert run_accept(capsys, target)[0] == 13
    config(pre_accept=["exit 0"])
    assert accept(capsys, target)[0] == 0 and row(db)["state"] == "applied"


def test_the_first_hook_that_does_not_continue_ends_the_list_and_post_never_fires(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    ready(db, target)
    ran = tmp_path / "ran"
    config(
        pre_accept=[f"count {ran}", "exit 1", f"count {ran}"],
        post_accept=[f"count {tmp_path}/post"],
    )
    assert run_accept(capsys, target)[0] == 11
    assert len(lines(ran)) == 1
    assert not (tmp_path / "post").exists()


def test_a_drop_in_hook_list_and_the_user_hook_both_fire_in_order(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    ready(db, target)
    order = tmp_path / "order"
    config(pre_accept=[f"stdin {tmp_path}/user; count {order}"])
    drop = Path(os.environ["HOME"]) / ".config" / "self-improve" / "config.d"
    drop.mkdir(mode=0o700)
    (drop / "10-extra.yaml").write_text(
        "hooks:\n  pre-accept:\n    - cmd: " + json.dumps(f"count {order}") + "\n"
    )
    (drop / "10-extra.yaml").chmod(0o600)
    assert accept(capsys, target)[0] == 0
    assert len(lines(order)) == 2 and (tmp_path / "user").exists()
    assert row(db)["state"] == "applied"


def test_a_second_hook_after_a_veto_in_a_drop_in_does_not_run(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    ready(db, target)
    config(pre_accept=["exit 1"])
    drop = Path(os.environ["HOME"]) / ".config" / "self-improve" / "config.d"
    drop.mkdir(mode=0o700)
    (drop / "10-extra.yaml").write_text(
        "hooks:\n  pre-accept:\n    - cmd: " + json.dumps(f"count {tmp_path}/late") + "\n"
    )
    (drop / "10-extra.yaml").chmod(0o600)
    assert run_accept(capsys, target)[0] == 11
    assert not (tmp_path / "late").exists()


def test_hook_decision_ids_reach_the_audit_record_after_the_command_ones(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    ready(db, target)
    config(pre_accept=['out \'{"decision_id": ["dec-7", "cli-1", "dec-7"]}\''])
    h = expected_plan(target).sha256()
    code, _, err = _run(
        capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN,
        "--decision-id", "cli-1", PID,
    )  # fmt: skip
    assert code == 0, err
    attempted = audit_records(db)[0]
    assert attempted["decision_id"] == ["cli-1", "dec-7"]


def test_pre_accept_runs_while_the_lease_and_the_target_lock_are_held_and_before_the_intent(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(pre_accept=["exit 0"])
    seen: dict[str, Any] = {}
    real = hooks.run_pre

    def spy(*a: Any, **k: Any) -> Any:
        seen["lease"] = db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
        seen["applies"] = len(applies(db))
        seen["audit"] = len(audit_records(db))
        seen["text"] = target.read_text()
        seen["tick"] = k.get("tick") is not None
        return real(*a, **k)

    monkeypatch.setattr(hooks, "run_pre", spy)
    assert accept(capsys, target)[0] == 0
    assert seen == {"lease": 1, "applies": 0, "audit": 0, "text": PRE, "tick": True}


def test_a_lease_lost_while_the_pre_accept_hook_runs_writes_nothing(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(pre_accept=["exit 0"])
    real = hooks.run_pre

    def steal(*a: Any, **k: Any) -> Any:
        db.conn.execute("DELETE FROM leases")  # taken over: the next renewal finds nothing
        db.conn.commit()
        k["tick"]()
        return real(*a, **k)

    monkeypatch.setattr(hooks, "run_pre", steal)
    code, out, _ = run_accept(capsys, target)
    assert (code, out["error"]["details"]["reason"]) == (20, "already_running")
    assert target.read_text() == PRE and audit_records(db) == [] and applies(db) == []


def test_undo_runs_pre_accept_too_and_a_veto_leaves_the_applied_file(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    target.write_text(POST)
    applied(db, target, target_sha256=sha(POST), target_size=len(POST))
    backup(db)
    config(pre_accept=[f"stdin {tmp_path}/in; exit 1"])
    h = expected_plan(
        target, action="undo", pre_sha256=sha(POST), size=len(POST), post_sha256=sha(PRE),
        edit_sha256=None,
    ).sha256()  # fmt: skip
    code, out, _ = run_accept_args(capsys, "undo", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert (code, out["error"]["details"]["reason"]) == (11, "hook_vetoed")
    assert json.loads((tmp_path / "in").read_text())["action"] == "undo"
    assert target.read_text() == POST and audit_records(db) == [] and applies(db) == []
    assert row(db)["state"] == "applied"


# --- post-accept ------------------------------------------------------------------------------


def test_post_accept_fires_once_after_the_outcome_record_with_the_payload(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    golden: Golden,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    seen = tmp_path / "in"
    count = tmp_path / "count"
    config(post_accept=[f"stdin {seen}; count {count}"])
    real = hooks.run_post
    during: dict[str, Any] = {}

    def spy(*a: Any, **k: Any) -> Any:
        during["records"] = [r["result"] for r in audit_records(db)]
        during["applies"] = len(applies(db))
        during["state"] = row(db)["state"]
        return real(*a, **k)

    monkeypatch.setattr(hooks, "run_post", spy)
    assert accept(capsys, target)[0] == 0
    assert during == {"records": ["attempted", "applied"], "applies": 0, "state": "applied"}
    assert len(lines(count)) == 1
    payload = json.loads(seen.read_text())
    assert schemacheck.errors(payload, "hooks/post-accept.json") == []
    assert (payload["result"], payload["action"]) == ("applied", "accept")
    assert (payload["pre_sha256"], payload["post_sha256"]) == (sha(PRE), sha(POST))
    for text in ("Run tests first.", "Always run tests."):
        assert text not in seen.read_text()
    golden.check_json("hook_post_accept_applied.json", payload)


def test_post_accept_after_an_undo_says_undone(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    target.write_text(POST)
    applied(db, target, target_sha256=sha(POST), target_size=len(POST))
    backup(db)
    config(post_accept=[f"stdin {tmp_path}/in"])
    h = expected_plan(
        target, action="undo", pre_sha256=sha(POST), size=len(POST), post_sha256=sha(PRE),
        edit_sha256=None,
    ).sha256()  # fmt: skip
    assert run_accept_args(capsys, "undo", "--yes", "--expect-plan", h, *HUMAN, PID)[0] == 0
    payload = json.loads((tmp_path / "in").read_text())
    assert schemacheck.errors(payload, "hooks/post-accept.json") == []
    assert (payload["action"], payload["result"]) == ("undo", "undone")
    assert (payload["pre_sha256"], payload["post_sha256"]) == (sha(POST), sha(PRE))
    assert target.read_text() == PRE


def test_post_accept_fires_for_a_stale_outcome_with_a_null_post_hash(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_accept=[f"stdin {tmp_path}/in; count {tmp_path}/n"])
    monkeypatch.setattr(
        apply, "pre_accept_hook", lambda _c, _i: (target.write_text(PRE + "my edit\n"), ())[1]
    )
    code, _, _ = run_accept(capsys, target)
    assert code == 20
    payload = json.loads((tmp_path / "in").read_text())
    assert schemacheck.errors(payload, "hooks/post-accept.json") == []
    assert (payload["result"], payload["post_sha256"]) == ("stale", None)
    assert len(lines(tmp_path / "n")) == 1
    assert row(db)["state"] == "stale"


def test_post_accept_fires_for_a_failed_write(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_accept=[f"stdin {tmp_path}/in; count {tmp_path}/n"])

    def broken(*_a: Any) -> Any:
        raise OSError("disk")

    monkeypatch.setattr(apply, "store_pre_image", broken)
    code, _, _ = run_accept(capsys, target)
    assert code == 12
    payload = json.loads((tmp_path / "in").read_text())
    assert schemacheck.errors(payload, "hooks/post-accept.json") == []
    assert (payload["result"], payload["post_sha256"]) == ("failed", None)
    assert len(lines(tmp_path / "n")) == 1 and row(db)["state"] == "failed"


@pytest.mark.parametrize("item", ["exit 1", "exit 13", "kill KILL", ("sleep 30", 0.5), "exit 127"])
def test_a_post_accept_failure_or_timeout_never_changes_the_stored_result(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    item: str | tuple[str, float],
) -> None:
    ready(db, target)
    config(post_accept=[item])
    code, doc, err = accept(capsys, target)
    assert code == 0, err
    assert (doc["result"], row(db)["state"], target.read_text()) == ("applied", "applied", POST)
    assert [r["result"] for r in audit_records(db)] == ["attempted", "applied"]
    assert applies(db) == []


def test_every_post_accept_hook_runs_once_even_after_one_fails(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    ready(db, target)
    config(post_accept=[f"count {tmp_path}/n; exit 1", f"count {tmp_path}/n"])
    assert accept(capsys, target)[0] == 0
    assert len(lines(tmp_path / "n")) == 2


def test_post_accept_renewing_a_lost_lease_is_ignored(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_accept=["exit 0"])
    real = hooks.run_post

    def steal(*a: Any, **k: Any) -> Any:
        db.conn.execute("DELETE FROM leases")
        db.conn.commit()
        return real(*a, **k)

    monkeypatch.setattr(hooks, "run_post", steal)
    assert accept(capsys, target)[0] == 0 and row(db)["state"] == "applied"


def test_a_veto_fires_no_post_accept_and_a_failed_audit_append_fires_none_either(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_accept=[f"count {tmp_path}/n"])

    def broken(self: Any) -> None:
        raise CliError("failed.audit_unwritable")

    monkeypatch.setattr(audit.Pending, "attempted", broken)
    assert run_accept(capsys, target)[0] != 0
    assert lines(tmp_path / "n") == []


def test_recovery_fires_no_hook_and_no_post_accept(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash between the outcome record and the state change; the real hooks are configured
    and must not run when the next command recovers the row."""
    ready(db, target)
    config(pre_accept=[f"count {tmp_path}/pre"], post_accept=[f"count {tmp_path}/post"])

    def die(*_a: Any, **_k: Any) -> Any:
        raise Crash

    real = apply._commit_outcome
    monkeypatch.setattr(apply, "_commit_outcome", die)
    with pytest.raises(Crash):
        accept(capsys, target)
    assert len(lines(tmp_path / "pre")) == 1 and lines(tmp_path / "post") == []
    monkeypatch.setattr(apply, "_commit_outcome", real)
    db.conn.execute("UPDATE leases SET expires_at = '2000-01-01T00:00:00.000000Z'")
    db.conn.commit()
    report = apply.recover(db, state_dir(db))
    assert len(report.recovered) == 1
    assert len(lines(tmp_path / "pre")) == 1 and lines(tmp_path / "post") == []
    assert row(db)["state"] == "applied"


# --- the payload builders ---------------------------------------------------------------------


def test_the_builders_refuse_nothing_but_carry_closed_values_only() -> None:
    pre = accepthooks.pre_accept_payload(
        proposal_id=PID,
        labels=["a=b"],
        action="undo",
        target_path="/x/y",
        tier="sensitive",
        plan_sha256="a" * 64,
    )
    assert schemacheck.errors(pre, "hooks/pre-accept.json") == []
    post = accepthooks.post_accept_payload(
        proposal_id=PID,
        labels=[],
        action="accept",
        result="failed",
        pre_sha256="a" * 64,
        post_sha256=None,
        tier="ordinary",
    )
    assert schemacheck.errors(post, "hooks/post-accept.json") == []


# --- helpers ----------------------------------------------------------------------------------


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    from . import test_accept

    return test_accept.run(capsys, *argv)


def run_accept(capsys: pytest.CaptureFixture[str], path: Path) -> tuple[int, dict[str, Any], str]:
    h = expected_plan(path).sha256()
    return run_accept_args(capsys, "accept", "--yes", "--expect-plan", h, *HUMAN, PID)


def run_accept_args(
    capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, dict[str, Any], str]:
    code, out, err = _run(capsys, "--json", *args)
    return code, (json.loads(out) if out.strip() else {}), err
