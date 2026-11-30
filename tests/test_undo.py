"""``undo`` end to end, its recovery and pre-image retention (issue #35).

Everything lives in the private temporary home of the autouse guard; faults are injected by
patching the ``gateway`` primitives, as in ``test_apply``.
"""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from self_improve import (
    apply,
    applyflow,
    audit,
    config,
    gateway,
    leases,
    parse,
    preimages,
    proposals,
    resolve,
    retention,
    statedir,
    store,
)
from self_improve.errors import CliError
from tests.schemacheck import assert_valid

from . import faketty
from .test_accept import (
    HUMAN,
    NOW,
    PID,
    POST,
    PRE,
    applied,
    backup,
    error,
    ready,
    row,
    run,
    sha,
)
from .test_apply import PRIMITIVES, Crash, Fault, Inv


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
    path.write_text(POST)
    path.chmod(0o644)
    return path


@pytest.fixture(autouse=True)
def no_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    faketty.no_terminal(monkeypatch)


def state_dir(db: store.Store) -> statedir.StateDir:
    return statedir.StateDir(db.path.parent)


def pre_image(db: store.Store, pid: str = PID) -> Path:
    return db.path.parent / "backups" / pid / "pre"


def applies(db: store.Store) -> list[Any]:
    return db.conn.execute("SELECT attempt_id FROM applies").fetchall()


def leftovers(path: Path) -> list[str]:
    return sorted(n for n in os.listdir(path.parent) if n.startswith(".si-"))


def records(db: store.Store) -> list[str]:
    return [f"{r['action']}:{r['result']}" for r in audit.read(0)]


def undo(
    capsys: pytest.CaptureFixture[str], *flags: str, pid: str = PID
) -> tuple[int, dict[str, Any], str]:
    """``undo --yes`` with the hash of its own dry run (a human actor)."""
    code, out, err = run(capsys, "--json", "undo", "--dry-run", pid)
    if code != 0:
        return code, (json.loads(out) if out.strip() else {}), err
    h = json.loads(out)["plan_sha256"]
    code, out, err = run(capsys, "--json", "undo", "--yes", "--expect-plan", h, *HUMAN, *flags, pid)
    return code, (json.loads(out) if out.strip() else {}), err


@pytest.fixture
def applied_target(db: store.Store, target: Path) -> Path:
    applied(db, target)
    backup(db)
    return target


def unchanged(db: store.Store, path: Path, text: str = POST) -> None:
    """A refused undo wrote nothing: file, proposal, copy, audit, intent rows and temp files."""
    assert path.read_text() == text
    assert row(db)["state"] == "applied"
    assert pre_image(db).read_text() == PRE
    assert audit.read(0) == [] and applies(db) == [] and leftovers(path) == []


# --- the live path -----------------------------------------------------------------------------


def test_undo_restores_the_pre_image_and_records_everything(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied_target.chmod(0o640)
    code, doc, err = undo(capsys)
    assert code == 0, err
    assert_valid(doc, "cli/undo.json")
    assert (doc["action"], doc["result"], doc["proposal"]["state"]) == ("undo", "undone", "undone")
    assert applied_target.read_text() == PRE
    assert stat.S_IMODE(applied_target.stat().st_mode) == 0o640  # the current mode
    p = row(db)
    assert p["state"] == "undone" and p["undone_at"] and p["finished_at"]
    assert (p["target_sha256"], p["target_size"]) == (sha(PRE), len(PRE))
    assert records(db) == ["undo:attempted", "undo:undone"]
    assert not pre_image(db).exists() and not pre_image(db).parent.exists()
    assert applies(db) == [] and leftovers(applied_target) == []
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_undo_text_output(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    h = json.loads(run(capsys, "--json", "undo", "--dry-run", PID)[1])["plan_sha256"]
    code, out, _ = run(capsys, "undo", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 0 and out.strip() == f"undone {PID}"


def test_undo_audit_records_carry_the_undo_inputs(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    assert undo(capsys)[0] == 0
    attempted, done = audit.read(0)
    assert attempted["inputs"]["pre_sha256"] == sha(POST)  # what the write replaces
    assert attempted["inputs"]["post_sha256"] == sha(PRE)  # the planned post-image
    assert done["attempt_id"] == attempted["attempt_id"] and done["result"] == "undone"


def _accept_then_undo(
    capsys: pytest.CaptureFixture[str], db: store.Store, path: Path, pre: bytes
) -> None:
    text = pre.decode()
    old = "Always run tests."
    post = text.replace(old, "Run tests first.").encode()
    path.write_bytes(pre)
    ready(
        db,
        path,
        pre_sha256=sha(pre),
        post_sha256=sha(post),
        target_sha256=sha(pre),
        target_size=len(pre),
    )
    code, out, err = run(capsys, "--json", "accept", "--dry-run", PID)
    assert code == 0, err
    h = json.loads(out)["plan_sha256"]
    assert run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)[0] == 0
    assert path.read_bytes() == post and pre_image(db).read_bytes() == pre
    code, _, err = undo(capsys)
    assert code == 0, err
    assert path.read_bytes() == pre  # exact bytes, hash equality
    assert sha(path.read_bytes()) == sha(pre)
    assert row(db)["state"] == "undone"


@pytest.mark.parametrize(
    "pre",
    [
        PRE.encode(),
        PRE.replace("\n", "\r\n").encode(),
        PRE.rstrip("\n").encode(),
        PRE.replace("\n", "\r\n").rstrip("\r\n").encode(),
        ("# Ünïcode ✓\n\nAlways run tests.\n").encode(),
    ],
    ids=["lf", "crlf", "no-final-newline", "crlf-no-final-newline", "unicode"],
)
def test_round_trip_restores_the_exact_original_bytes(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, pre: bytes
) -> None:
    _accept_then_undo(capsys, db, target, pre)


# --- refusals: state, target and copy untouched ----------------------------------------------


def test_target_changed_leaves_everything(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    code, _, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 0
    applied_target.write_text(POST + "my later edit\n")
    code, out, _ = run(capsys, "--json", "undo", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert (code, error(out)["reason"]) == (20, "target_changed")
    unchanged(db, applied_target, POST + "my later edit\n")


def test_target_changed_names_the_latest_later_applied_proposal(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    later = store.format_ts(NOW + timedelta(hours=1))
    latest = store.format_ts(NOW + timedelta(hours=2))
    applied(db, applied_target, "sp-bbbbbbbb", applied_at=later)
    applied(db, applied_target, "sp-cccccccc", applied_at=latest)
    applied(db, applied_target, "sp-dddddddd", applied_at=store.format_ts(NOW - timedelta(hours=1)))
    applied(db, applied_target.parent / "other.md", "sp-eeeeeeee", applied_at=latest)
    applied(db, applied_target, "sp-ffffffff", "undone", applied_at=latest)
    applied_target.write_text(POST + "x\n")
    for flags in (("--dry-run",), ("--yes", "--expect-plan", "a" * 64, *HUMAN)):
        code, out, _ = run(capsys, "--json", "undo", *flags, PID)
        assert code == 20
        assert error(out)["reason"] == "target_changed"
        assert error(out)["proposal_id"] == "sp-cccccccc"
    assert row(db)["state"] == "applied"


def test_target_changed_ignores_malformed_and_equal_applied_at(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied(db, applied_target, "sp-bbbbbbbb", applied_at="zzz not a time")
    applied(db, applied_target, "sp-cccccccc", applied_at=store.format_ts(NOW))  # equal
    applied_target.write_text(POST + "x\n")
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and error(out)["proposal_id"] == "sp-cccccccc"  # equal counts, malformed no
    with db.write() as tx:
        tx.execute("DELETE FROM proposals WHERE id = 'sp-cccccccc'")
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and "proposal_id" not in error(out)


def test_target_changed_names_nothing_when_its_own_applied_at_is_malformed(
    db: store.Store, applied_target: Path
) -> None:
    applied(db, applied_target, "sp-bbbbbbbb", applied_at=store.format_ts(NOW + timedelta(hours=1)))
    err = CliError("refused.target_changed")
    with db.read() as conn:
        found = proposals.get(conn, PID)
        assert found is not None
        # (a stored row with such a value fails the load, so the guard is checked on a copy)
        p = dataclasses.replace(found, data={**found.data, "applied_at": "not a time"})
        assert applyflow._name_later(conn, p, err) is err


def test_target_changed_names_nothing_when_no_later_proposal_exists(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied_target.write_text("something else\n")
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "target_changed")
    assert "proposal_id" not in error(out)


def test_a_missing_target_is_target_changed(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied_target.unlink()
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "target_changed")


def test_backup_expired_when_the_copy_or_its_folder_is_gone(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    pre_image(db).unlink()
    code, out, _ = run(capsys, "--json", "undo", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert (code, error(out)["reason"]) == (20, "backup_expired")
    pre_image(db).parent.rmdir()
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "backup_expired")
    assert applied_target.read_text() == POST and row(db)["state"] == "applied"
    assert audit.read(0) == []


@pytest.mark.parametrize(
    "tamper",
    [
        lambda b: b.write_bytes(PRE.encode().replace(b"Always", b"Alwayz")),  # one byte
        lambda b: b.write_bytes(PRE.encode()[:-5]),  # truncated
        lambda b: b.write_bytes(PRE.encode() + b"x"),  # extended
        lambda b: b.write_bytes(b""),
        lambda b: b.write_bytes(b"\xff\xfe" + PRE.encode()),  # not UTF-8
    ],
    ids=["flipped", "truncated", "extended", "empty", "garbage"],
)
def test_a_corrupt_copy_is_refused_before_anything_is_written(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    tamper: Callable[[Path], object],
) -> None:
    tamper(pre_image(db))
    for flags in (("--dry-run",), ("--yes", "--expect-plan", "a" * 64, *HUMAN)):
        code, out, _ = run(capsys, "--json", "undo", *flags, PID)
        assert (code, error(out)["reason"]) == (20, "backup_corrupt")
    assert applied_target.read_text() == POST and row(db)["state"] == "applied"
    assert audit.read(0) == [] and applies(db) == [] and leftovers(applied_target) == []


def test_a_copy_with_a_matching_hash_that_is_not_utf8_is_refused(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    blob = b"\xff\xfe binary"
    pre_image(db).write_bytes(blob)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET pre_sha256 = ?", (sha(blob),))
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "backup_corrupt")
    assert applied_target.read_text() == POST


def test_a_symlinked_copy_or_folder_is_never_read(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside-copy"
    outside.write_text(PRE)  # the right bytes, in the wrong place
    pre_image(db).unlink()
    pre_image(db).symlink_to(outside)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "backup_corrupt")
    pre_image(db).unlink()
    pre_image(db).parent.rmdir()
    folder = tmp_path / "outside-folder"
    folder.mkdir()
    (folder / "pre").write_text(PRE)
    pre_image(db).parent.symlink_to(folder)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and error(out)["reason"] in ("backup_corrupt", "backup_expired")
    assert applied_target.read_text() == POST and outside.read_text() == PRE


@pytest.mark.parametrize("state", ["ready", "failed", "stale", "rejected", "unresolved"])
def test_undo_of_a_proposal_that_is_not_applied_is_not_ready(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, state: str
) -> None:
    applied(db, target, state=state)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"], error(out)["state"]) == (20, "not_ready", state)
    assert row(db)["state"] == state and audit.read(0) == []


def test_undo_of_an_undone_proposal_exits_10(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    assert undo(capsys)[0] == 0
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["code"], error(out)["state"]) == (10, "not_found", "undone")
    code, out, _ = run(capsys, "--json", "undo", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert code == 10


# --- hostile targets -----------------------------------------------------------------------------


def test_a_symlink_in_place_of_the_target_is_refused_and_its_destination_untouched(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, tmp_path: Path
) -> None:
    victim = tmp_path / "victim.md"
    victim.write_text(POST)
    applied_target.unlink()
    applied_target.symlink_to(victim)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and error(out)["reason"] in ("refused_target", "target_changed")
    code, _, _ = undo(capsys)
    assert code == 20 and victim.read_text() == POST and applied_target.is_symlink()
    assert row(db)["state"] == "applied" and audit.read(0) == []


def test_a_symlinked_parent_directory_is_refused(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "moved"
    applied_target.parent.rename(elsewhere)
    applied_target.parent.symlink_to(elsewhere)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and error(out)["reason"] in ("refused_target", "target_changed")
    assert (elsewhere / "SKILL.md").read_text() == POST and row(db)["state"] == "applied"


def test_a_hard_linked_target_is_refused_and_the_other_name_untouched(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    other = applied_target.parent / "alias.md"
    os.link(applied_target, other)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and error(out)["reason"] == "refused_target"
    assert other.read_text() == POST and applied_target.read_text() == POST
    assert row(db)["state"] == "applied"


def test_a_read_only_target_is_refused(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    applied_target.chmod(0o444)
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert code == 20 and error(out)["reason"] == "refused_target"
    assert applied_target.read_text() == POST


def test_a_target_swapped_for_other_bytes_after_confirmation_is_stale_and_kept(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        apply, "pre_accept_hook", lambda _c, _i: (applied_target.write_text("mine\n"), ())[1]
    )
    code, _, _ = undo(capsys)
    assert code == 20
    assert applied_target.read_text() == "mine\n"  # the later edit is never lost
    assert row(db)["state"] == "applied"  # an undo never moves to stale
    assert pre_image(db).read_text() == PRE  # kept: the retry needs it
    assert records(db) == ["undo:attempted", "undo:stale"]
    assert applies(db) == [] and leftovers(applied_target) == []


def test_a_target_replaced_by_a_link_after_confirmation_is_stale_and_untouched(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    victim = tmp_path / "victim.md"
    victim.write_text("precious\n")

    def swap() -> None:
        applied_target.unlink()
        applied_target.symlink_to(victim)

    monkeypatch.setattr(apply, "pre_accept_hook", lambda _c, _i: (swap(), ())[1])
    code, _, _ = undo(capsys)
    assert code == 20 and victim.read_text() == "precious\n"
    assert applied_target.is_symlink() and row(db)["state"] == "applied"
    assert pre_image(db).read_text() == PRE and leftovers(applied_target) == []


def test_the_held_bytes_must_still_be_the_stored_pre_image(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    confirmed = _confirmed_undo(db)
    bad = confirmed.derived.__class__(**{**confirmed.derived.__dict__, "post": b"other bytes\n"})
    forged = confirmed.__class__(**{**confirmed.__dict__, "derived": bad})
    with pytest.raises(Exception) as caught:
        apply.apply_confirmed(forged, Inv())  # type: ignore[arg-type]
    assert error_reason(caught.value) == "backup_corrupt"
    assert applied_target.read_text() == POST and audit.read(0) == [] and applies(db) == []
    leases.release(db, confirmed.lease)


def test_the_held_bytes_check_runs_before_the_pre_accept_hook(
    db: store.Store, applied_target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    confirmed = _confirmed_undo(db)
    bad = confirmed.derived.__class__(**{**confirmed.derived.__dict__, "post": b"other bytes\n"})
    forged = confirmed.__class__(**{**confirmed.__dict__, "derived": bad})
    calls: list[str] = []
    monkeypatch.setattr(apply, "pre_accept_hook", lambda *_a: (calls.append("hook"), ())[1])
    with pytest.raises(CliError):
        apply.apply_confirmed(forged, Inv())  # type: ignore[arg-type]
    assert calls == []
    leases.release(db, confirmed.lease)


def error_reason(exc: BaseException) -> str:
    return str(getattr(exc, "details", {}).get("reason"))


# --- sensitive tier -----------------------------------------------------------------------------


@pytest.fixture
def sensitive(isolated_environment: Path, db: store.Store) -> Path:
    path = isolated_environment / ".config" / "tool" / "settings.md"
    path.parent.mkdir(parents=True)
    path.write_text(POST)
    path.chmod(0o644)
    applied(db, path, tier="sensitive")
    backup(db)
    return path


def test_a_sensitive_undo_needs_allow_sensitive_on_a_terminal_and_never_yes(
    capsys: pytest.CaptureFixture[str], db: store.Store, sensitive: Path, monkeypatch: Any
) -> None:
    code, out, _ = run(capsys, "--json", "undo", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    code, out, _ = run(
        capsys, "--json", "undo", "--yes", "--allow-sensitive", "--expect-plan", "a" * 64, *HUMAN,
        PID,
    )  # fmt: skip
    assert (code, error(out)["reason"]) == (20, "sensitive_not_allowed")
    assert sensitive.read_text() == POST
    faketty.install(monkeypatch, "y\n")
    assert run(capsys, "undo", "--allow-sensitive", PID)[0] == 0
    assert sensitive.read_text() == PRE and row(db)["state"] == "undone"


# --- crash recovery of an undo (the undo column of the outcome table) ----------------------------


def _confirmed_undo(db: store.Store, pid: str = PID) -> Any:
    cfg = config.load(strict=True)
    ctx = resolve.build_context(cfg)
    with db.read() as conn:
        p = applyflow._load(conn, pid)
    derived = applyflow.derive("undo", p, cfg, ctx, state_dir(db), parse.ParseBudget())
    return applyflow.ConfirmedPlan(
        derived=derived,
        confirmed_by="yes",
        allow_sensitive=False,
        db=db,
        state=state_dir(db),
        lease=leases.acquire(db, pid),
        cfg=cfg,
        actor="human:tester",
        actor_source="flag",
        decision_ids=(),
        stdin_tty=False,
    )


def _crash_undo_at(monkeypatch: pytest.MonkeyPatch, point: int, db: store.Store) -> None:
    confirmed = _confirmed_undo(db)

    def die(*_a: Any, **_k: Any) -> Any:
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(apply, "settle_temp", lambda *_a: 0)  # a real kill runs no ``finally``
        m.setattr(apply.Sequence, "_drop_unexchanged_temp", lambda *_a: None)
        if point == 1:  # after the intent insert, before the attempted record
            m.setattr(audit.Pending, "attempted", die)
        elif point == 2:  # after attempted, before anything is written to the target
            m.setattr(apply.Sequence, "run", die)
        elif point == 3:  # after the exchange, before the old file is removed
            m.setattr(apply.Sequence, "_remove_old", die)
        elif point == 4:  # after the outcome record, before the state change
            m.setattr(apply, "_commit_outcome", die)
        else:  # after the state change, before the copy is removed
            m.setattr(apply, "_drop_failed_pre_image", die)
        with pytest.raises(Crash):
            apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
    leases.release(db, confirmed.lease)


@pytest.mark.parametrize(
    ("point", "state", "text", "results", "copy"),
    [
        (1, "applied", POST, [], True),
        (2, "applied", POST, ["undo:attempted", "undo:failed"], True),
        (3, "undone", PRE, ["undo:attempted", "undo:undone"], False),
        (4, "undone", PRE, ["undo:attempted", "undo:undone"], False),
        (5, "undone", PRE, ["undo:attempted", "undo:undone"], True),  # a prune removes it
    ],
)
def test_recovery_of_each_kill_point_follows_the_undo_column(
    db: store.Store,
    applied_target: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: int,
    state: str,
    text: str,
    results: list[str],
    copy: bool,
) -> None:
    _crash_undo_at(monkeypatch, point, db)
    fired: list[str] = []
    monkeypatch.setattr(apply, "pre_accept_hook", lambda *_a: (fired.append("pre"), ())[1])
    monkeypatch.setattr(apply, "post_accept_hook", lambda *_a: fired.append("post"))
    report = apply.recover(db, state_dir(db))
    assert fired == [] and applies(db) == []
    assert len(report.recovered) == (0 if point == 5 else 1)
    assert (row(db)["state"], applied_target.read_text()) == (state, text)
    assert row(db)["reason"] is None  # an undo never records write_failed
    assert records(db) == results
    assert pre_image(db).exists() is copy
    assert leftovers(applied_target) == []
    assert apply.recover(db, state_dir(db)).recovered == []  # idempotent
    assert (row(db)["undone_at"] is None) == (state == "applied")


def test_a_crash_after_the_state_change_is_repaired_by_prune(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _crash_undo_at(monkeypatch, 5, db)
    assert pre_image(db).exists() and row(db)["state"] == "undone"
    code, out, _ = run(capsys, "--json", "prune")
    assert code == 0 and json.loads(out)["removed"]["backups"] == 1
    assert not pre_image(db).parent.exists()


def test_recovery_of_an_undo_never_overwrites_a_later_edit(
    db: store.Store, applied_target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _crash_undo_at(monkeypatch, 2, db)
    applied_target.write_text("edited after the crash\n")
    apply.recover(db, state_dir(db))
    assert applied_target.read_text() == "edited after the crash\n"
    assert row(db)["state"] == "applied"  # an undo never moves to stale
    assert records(db) == ["undo:attempted", "undo:stale"]
    assert pre_image(db).exists()


def test_a_failed_undo_leaves_the_proposal_applied_and_can_be_retried(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as m:
        m.setattr(
            gateway,
            "rename_exchange_at",
            lambda *_a: (_ for _ in ()).throw(OSError(errno.EIO, "x")),
        )
        code, doc, _ = undo(capsys)
    assert code == 12 and doc["error"]["details"]["reason"] == "write_failed"
    assert applied_target.read_text() == POST and row(db)["state"] == "applied"
    assert pre_image(db).read_text() == PRE and leftovers(applied_target) == []
    assert records(db) == ["undo:attempted", "undo:failed"]
    code, _, err = undo(capsys)
    assert code == 0, err
    assert applied_target.read_text() == PRE and row(db)["state"] == "undone"


def _fresh(db: store.Store, root: Path, n: int, tag: str) -> tuple[Path, str]:
    path = root / "w" / f"{tag}{n}" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(POST)
    path.chmod(0o644)
    pid = f"sp-{chr(97 + n // 26)}{chr(97 + n % 26)}{tag * 6}"
    applied(db, path, pid)
    backup(db, PRE, pid)
    return path, pid


def _sweep(
    db: store.Store,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: Callable[[], BaseException],
    tag: str,
) -> None:
    path, pid = _fresh(db, root, 0, tag)
    count = Fault(0, lambda: OSError(errno.EIO, "unused"))
    confirmed = _confirmed_undo(db, pid)
    with monkeypatch.context() as m:
        count.install(m)
        apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
    assert count.count >= 30
    for n in range(1, count.count + 1):
        path, pid = _fresh(db, root, n, tag)
        confirmed = _confirmed_undo(db, pid)
        with monkeypatch.context() as m:
            Fault(n, how).install(m)
            try:
                apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
            except (Crash, Exception):
                pass
        leases.release(db, confirmed.lease)
        apply.recover(db, state_dir(db))
        state = db.conn.execute("SELECT state FROM proposals WHERE id = ?", (pid,)).fetchone()[0]
        text = path.read_text()
        assert text in (PRE, POST), (n, text)
        assert (state, text) in (("applied", POST), ("undone", PRE)), (n, state, text)
        if state == "applied":  # a failed undo keeps its copy for the retry
            assert (db.path.parent / "backups" / pid / "pre").read_text() == PRE, n
        assert db.conn.execute("SELECT COUNT(*) FROM applies").fetchone()[0] == 0, n
        left = [x for x in os.listdir(path.parent) if x.startswith(".si-")]
        assert not [x for x in left if not x.startswith(apply.ORPHAN_PREFIX)], (n, left)


def test_a_fault_at_every_primitive_call_leaves_a_consistent_undo(
    db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert set(PRIMITIVES)
    _sweep(db, isolated_environment, monkeypatch, lambda: OSError(errno.EIO, "injected"), "f")


def test_a_crash_at_every_primitive_call_of_an_undo_is_recovered(
    db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sweep(db, isolated_environment, monkeypatch, Crash, "c")


def test_a_failed_or_stale_undo_writes_no_log_entry(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    applied_target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered: list[str] = []
    monkeypatch.setattr(retention, "log_entered", lambda *a: entered.append(a[0].state) or True)
    with monkeypatch.context() as m:
        m.setattr(
            gateway,
            "rename_exchange_at",
            lambda *_a: (_ for _ in ()).throw(OSError(errno.EIO, "x")),
        )
        code, _, _ = undo(capsys)
    assert code == 12 and entered == []
    code, _, _ = undo(capsys)
    assert code == 0 and entered == ["undone"]


# --- retention ---------------------------------------------------------------------------------

DAY = 86400


def windows(backups: int = 90 * DAY) -> retention.Windows:
    return retention.Windows(proposals=90 * DAY, backups=backups, open=14 * DAY)


def ago(days: int) -> str:
    return store.format_ts(NOW - timedelta(days=days))


def test_an_applied_copy_goes_after_retention_backups_and_the_row_stays(
    db: store.Store, target: Path
) -> None:
    applied(db, target, "sp-aaaaaaaa", applied_at=ago(8))
    applied(db, target, "sp-bbbbbbbb", applied_at=ago(6))
    for pid in ("sp-aaaaaaaa", "sp-bbbbbbbb"):
        backup(db, PRE, pid)
    dry = retention.count_removable(db, windows(7 * DAY))
    assert dry.removed.backups == 1 and dry.removed.proposals == 0
    assert pre_image(db, "sp-aaaaaaaa").exists()  # a dry run removes nothing
    report = retention.run(db, windows(7 * DAY), None, decision_ids=[])
    assert report.removed.backups == 1 and report.removed.proposals == 0
    assert not pre_image(db, "sp-aaaaaaaa").parent.exists()
    assert pre_image(db, "sp-bbbbbbbb").exists()
    assert row(db, "sp-aaaaaaaa")["state"] == "applied"  # undo now says backup_expired


def test_an_applied_copy_with_a_malformed_timestamp_is_kept(db: store.Store, target: Path) -> None:
    applied(db, target, "sp-aaaaaaaa", applied_at="not a time")
    backup(db, PRE, "sp-aaaaaaaa")
    assert retention.run(db, windows(7 * DAY), None, decision_ids=[]).removed.backups == 0
    assert pre_image(db, "sp-aaaaaaaa").exists()


def test_undone_and_failed_copies_go_on_prune_and_a_rejected_one_stays(
    db: store.Store, target: Path
) -> None:
    for pid, state in (
        ("sp-aaaaaaaa", "undone"),
        ("sp-bbbbbbbb", "failed"),
        ("sp-cccccccc", "rejected"),
    ):
        fields = {"finished_at": ago(0)}
        applied(db, target, pid, "undone" if state == "undone" else "applied", **fields)
        with db.write() as tx:
            tx.execute("UPDATE proposals SET state = ? WHERE id = ?", (state, pid))
        backup(db, PRE, pid)
    report = retention.run(db, windows(), None, decision_ids=[])
    assert report.removed.backups == 2 and report.removed.proposals == 0
    assert not (db.path.parent / "backups" / "sp-aaaaaaaa").exists()
    assert not (db.path.parent / "backups" / "sp-bbbbbbbb").exists()
    assert pre_image(db, "sp-cccccccc").exists()  # kept until its row is removed


def test_a_stale_then_rejected_copy_is_kept_through_prune(db: store.Store, target: Path) -> None:
    applied(db, target, "sp-aaaaaaaa", "applied", finished_at=ago(1))
    backup(db, PRE, "sp-aaaaaaaa")
    with db.write() as tx:
        tx.execute("UPDATE proposals SET state = 'stale'")
    assert retention.run(db, windows(), None, decision_ids=[]).removed.backups == 0
    with db.write() as tx:
        tx.execute("UPDATE proposals SET state = 'rejected'")
    assert retention.run(db, windows(), None, decision_ids=[]).removed.backups == 0
    assert pre_image(db, "sp-aaaaaaaa").exists()
    with db.write() as tx:
        tx.execute("UPDATE proposals SET finished_at = ?", (ago(100),))
    report = retention.run(db, windows(), None, decision_ids=[])
    assert (report.removed.proposals, report.removed.backups) == (1, 1)  # the row went


def test_a_stale_copy_is_kept_until_its_row_is_removed(db: store.Store, target: Path) -> None:
    applied(db, target, "sp-aaaaaaaa", "applied", finished_at=ago(1))
    applied(db, target, "sp-bbbbbbbb", "applied", finished_at=ago(100))
    with db.write() as tx:
        tx.execute("UPDATE proposals SET state = 'stale'")
    for pid in ("sp-aaaaaaaa", "sp-bbbbbbbb"):
        backup(db, PRE, pid)
    dry = retention.count_removable(db, windows())
    assert (dry.removed.proposals, dry.removed.backups) == (1, 1)
    report = retention.run(db, windows(), None, decision_ids=[])
    assert (report.removed.proposals, report.removed.backups) == (1, 1)
    assert pre_image(db, "sp-aaaaaaaa").exists()
    assert not (db.path.parent / "backups" / "sp-bbbbbbbb").exists()


def test_a_copy_with_a_live_lease_or_an_intent_row_is_kept(db: store.Store, target: Path) -> None:
    applied(db, target, "sp-aaaaaaaa", "applied", finished_at=ago(1))
    applied(db, target, "sp-bbbbbbbb", "applied", finished_at=ago(1))
    with db.write() as tx:
        tx.execute("UPDATE proposals SET state = 'undone'")
    for pid in ("sp-aaaaaaaa", "sp-bbbbbbbb"):
        backup(db, PRE, pid)
    lease = leases.acquire(db, "sp-aaaaaaaa")
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, parent,"
            " pre_sha256, post_sha256, temp_name, audit_offset, created_at)"
            " VALUES ('at-x', 'sp-bbbbbbbb', 'undo', '/t/x', '/t', ?, ?, '.si-1-x', 0, 't')",
            (sha(POST), sha(PRE)),
        )
    assert preimages.removable_ids(db, state_dir(db), backups_seconds=DAY, now=NOW) == []
    leases.release(db, lease)


def test_an_orphan_folder_goes_and_other_names_are_never_touched(
    db: store.Store, target: Path, tmp_path: Path
) -> None:
    backup(db, PRE, "sp-zzzzzzzz")  # no row
    root = db.path.parent / "backups"
    (root / "not-an-id").mkdir()
    (root / "not-an-id" / "keep").write_text("x")
    (root / "stray-file").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "pre").write_text("outside")
    (root / "sp-yyyyyyyy").symlink_to(outside)  # an id-shaped link is never followed
    report = retention.run(db, windows(), None, decision_ids=[])
    assert report.removed.backups == 1
    assert not (root / "sp-zzzzzzzz").exists()
    assert (root / "not-an-id" / "keep").exists() and (root / "stray-file").exists()
    assert (outside / "pre").read_text() == "outside" and (root / "sp-yyyyyyyy").is_symlink()


def test_prune_through_the_cli_reports_backups(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    with db.write() as tx:
        tx.execute("UPDATE proposals SET applied_at = ?", (ago(120),))
    code, out, _ = run(capsys, "--json", "prune", "--dry-run")
    assert code == 0 and json.loads(out)["removed"]["backups"] == 1
    assert pre_image(db).exists()
    code, out, _ = run(capsys, "--json", "prune")
    doc = json.loads(out)
    assert_valid(doc, "cli/prune.json")
    assert doc["removed"]["backups"] == 1 and doc["removed"]["proposals"] == 1
    assert not pre_image(db).parent.exists()


def test_a_pruned_copy_makes_undo_say_backup_expired(
    capsys: pytest.CaptureFixture[str], db: store.Store, applied_target: Path
) -> None:
    assert retention.run(db, windows(), None, decision_ids=[]).removed.backups == 0
    with db.write() as tx:
        tx.execute("UPDATE proposals SET applied_at = ?", (ago(8),))
    retention.run(db, windows(7 * DAY), None, decision_ids=[])
    code, out, _ = run(capsys, "--json", "undo", "--dry-run", PID)
    assert (code, error(out)["reason"]) == (20, "backup_expired")


def test_a_dry_run_counts_only_directories(db: store.Store, target: Path) -> None:
    backup(db, PRE, "sp-zzzzzzzz")
    (db.path.parent / "backups" / "sp-yyyyyyyy").write_text("a file named like an id")
    dry = retention.count_removable(db, windows())
    assert dry.removed.backups == 1
    assert retention.run(db, windows(), None, decision_ids=[]).removed.backups == 1


def test_a_folder_that_cannot_be_removed_warns_cleanup_incomplete(
    db: store.Store, target: Path
) -> None:
    backup(db, PRE, "sp-zzzzzzzz")
    (db.path.parent / "backups" / "sp-zzzzzzzz" / "sub").mkdir()  # a sub-directory stays
    report = retention.run(db, windows(), None, decision_ids=[])
    assert report.removed.backups == 0 and report.warnings == ["cleanup_incomplete"]
    assert (db.path.parent / "backups" / "sp-zzzzzzzz").exists()


def test_a_lease_taken_before_removal_keeps_the_folder(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup(db, PRE, "sp-zzzzzzzz")
    ids = preimages.removable_ids(db, state_dir(db), backups_seconds=DAY, now=NOW)
    assert ids == ["sp-zzzzzzzz"]
    leases.acquire(db, "sp-zzzzzzzz")
    removed, failed = preimages.remove(db, state_dir(db), ids, backups_seconds=DAY, now=NOW)
    assert (removed, failed) == (0, 0) and pre_image(db, "sp-zzzzzzzz").exists()


def test_a_folder_already_gone_is_not_counted_as_failed(db: store.Store, target: Path) -> None:
    backup(db, PRE, "sp-zzzzzzzz")
    ids = preimages.removable_ids(db, state_dir(db), backups_seconds=DAY, now=NOW)
    assert ids == ["sp-zzzzzzzz"]
    shutil.rmtree(db.path.parent / "backups" / "sp-zzzzzzzz")  # a concurrent undo took it
    removed, failed = preimages.remove(db, state_dir(db), ids, backups_seconds=DAY, now=NOW)
    assert (removed, failed) == (0, 0)


def test_preimages_makes_no_direct_file_or_os_call() -> None:
    text = Path(preimages.__file__).read_text()
    assert "import os" not in text and "open(" not in text
