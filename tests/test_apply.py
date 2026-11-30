"""The write sequence, the intent row, the exchange rename and crash recovery (issue #34).

Every file lives in a private temporary home (the autouse guard); faults are injected by patching
the ``gateway`` primitives ``apply.py`` uses, so every step of the sequence is covered.
"""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from self_improve import (
    apply,
    audit,
    cli,
    gateway,
    leases,
    retention,
    sigexit,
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
    expected_plan,
    ready,
    row,
    run,
    sha,
)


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


@pytest.fixture(autouse=True)
def no_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    faketty.no_terminal(monkeypatch)


def accept(capsys: pytest.CaptureFixture[str], path: Path) -> tuple[int, dict[str, Any], str]:
    h = expected_plan(path).sha256()
    code, out, err = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    return code, (json.loads(out) if out.strip() else {}), err


def audit_records(db: store.Store) -> list[dict[str, Any]]:
    return audit.read(0)


def applies(db: store.Store) -> list[tuple[Any, ...]]:
    return db.conn.execute("SELECT attempt_id, temp_name FROM applies").fetchall()


def leftovers(path: Path) -> list[str]:
    return sorted(n for n in os.listdir(path.parent) if n.startswith(".si-"))


def state_dir(db: store.Store) -> statedir.StateDir:
    return statedir.StateDir(db.path.parent)


# --- the live path ----------------------------------------------------------------------------


def with_draft_session(db: store.Store, fake_script: Any) -> None:
    from tests.fakemod import fake as fakedocs

    with db.write() as tx:
        tx.execute("UPDATE proposals SET csession_id = ?", (fakedocs.SESSION,))
    fake_script.script(
        "claude-session",
        "status",
        {
            "doc": {
                "labels": sorted(
                    ["kind=improve", "owner=self-improve", f"proposal={PID}", "retro=ra-abcdefgh"]
                )
            }
        },
    )


def test_accept_forgets_the_draft_session_in_step_15(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, fake_script: Any
) -> None:
    ready(db, target)
    with_draft_session(db, fake_script)
    code, doc, _ = accept(capsys, target)
    assert code == 0 and doc["proposal"]["state"] == "applied"
    assert [c["step"] for c in fake_script.calls("claude-session")] == ["status", "forget"]
    assert db.conn.execute("SELECT result FROM session_cleanup").fetchall() == [("purged",)]


def test_a_failing_forget_never_fails_the_accept_and_prune_retries(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, fake_script: Any
) -> None:
    ready(db, target)
    with_draft_session(db, fake_script)
    fake_script.script("claude-session", "forget", {"exit": 1})
    code, doc, _ = accept(capsys, target)
    assert code == 0 and doc["proposal"]["state"] == "applied"
    assert db.conn.execute("SELECT * FROM session_cleanup").fetchall() == []


def test_a_stale_accept_forgets_the_session_too(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, fake_script: Any
) -> None:
    ready(db, target)
    with_draft_session(db, fake_script)
    h = expected_plan(target).sha256()
    target.write_text(PRE + "edited\n")  # the target changed after the plan: step 5 stale
    code, _, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 20 and row(db)["state"] == "stale"
    assert db.conn.execute("SELECT result FROM session_cleanup").fetchall() == [("purged",)]


def test_accept_writes_the_target_and_records_everything(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path
) -> None:
    target.chmod(0o640)
    ready(db, target)
    code, doc, _ = accept(capsys, target)
    assert code == 0
    assert_valid(doc, "cli/accept.json")
    assert doc["result"] == "applied" and doc["proposal"]["state"] == "applied"
    assert doc["proposal"]["changed_lines"] == 2  # one line removed, one added
    assert doc["proposal"]["changed_ratio"] == pytest.approx(1 / 3)
    assert target.read_text() == POST
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert leftovers(target) == [] and applies(db) == []
    p = row(db)
    assert (p["state"], p["target_sha256"], p["target_size"]) == (
        "applied",
        sha(POST),
        len(POST),
    )
    records = audit_records(db)
    assert [r["result"] for r in records] == ["attempted", "applied"]
    assert records[0]["attempt_id"] == records[1]["attempt_id"]
    assert records[0]["inputs"]["post_sha256"] == sha(POST)
    copy = db.path.parent / "backups" / PID / "pre"
    assert copy.read_text() == PRE and stat.S_IMODE(copy.stat().st_mode) == 0o600


def test_the_intent_row_exists_before_the_attempted_record_and_the_write(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    seen: dict[str, Any] = {}
    real = audit.Pending.attempted

    def spy(self: audit.Pending) -> None:
        seen["rows"] = db.conn.execute(
            "SELECT audit_offset, backup_path, temp_name FROM applies"
        ).fetchall()
        seen["file"] = target.read_text()
        real(self)

    monkeypatch.setattr(audit.Pending, "attempted", spy)
    assert accept(capsys, target)[0] == 0
    ((offset, backup, temp),) = seen["rows"]
    assert offset == 0 and backup == f"backups/{PID}/pre" and apply.TEMP_RE.match(temp)
    assert seen["file"] == PRE


def test_a_failed_first_audit_append_deletes_the_intent_and_writes_nothing(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def boom(_self: audit.Pending) -> None:
        raise CliError("failed.store_unwritable")

    monkeypatch.setattr(audit.Pending, "attempted", boom)
    code, _, _ = accept(capsys, target)
    assert code == 12
    assert target.read_text() == PRE and applies(db) == [] and leftovers(target) == []
    assert row(db)["state"] == "ready"
    assert not (db.path.parent / "backups" / PID).exists()


def test_the_lease_is_renewed_at_phase_boundaries_and_released(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    calls: list[int] = []
    real = leases.renew

    def counting(s: store.Store, lease: leases.Lease, **kw: bool) -> leases.Lease | None:
        calls.append(1)
        return real(s, lease, **kw)

    monkeypatch.setattr(leases, "renew", counting)
    assert accept(capsys, target)[0] == 0
    assert len(calls) >= 4
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_a_lease_taken_over_stops_before_any_write(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    count = {"n": 0}

    def lost(_s: store.Store, _lease: leases.Lease, **_kw: bool) -> None:
        count["n"] += 1
        return None if count["n"] >= 3 else _lease  # type: ignore[return-value]

    monkeypatch.setattr(leases, "renew", lost)
    code, _, _ = accept(capsys, target)
    assert code == 20
    assert target.read_text() == PRE and leftovers(target) == []
    assert len(applies(db)) == 1  # recovery settles it; the lease holder is someone else now


# --- changes between the plan and the swap ----------------------------------------------------


def _hook(monkeypatch: pytest.MonkeyPatch, action: Callable[[], object]) -> None:
    """Run ``action`` after the confirmation and the lease, before the write sequence."""
    monkeypatch.setattr(apply, "pre_accept_hook", lambda _c, _i: (action(), ())[1])


def test_an_edit_after_the_plan_is_stale_never_an_overwrite(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    _hook(monkeypatch, lambda: target.write_text(PRE + "my edit\n"))
    code, _, _ = accept(capsys, target)
    assert code == 20
    assert target.read_text() == PRE + "my edit\n"
    assert row(db)["state"] == "stale" and applies(db) == [] and leftovers(target) == []
    assert [r["result"] for r in audit_records(db)] == ["attempted", "stale"]
    assert (db.path.parent / "backups" / PID / "pre").exists()  # kept on stale


def test_a_mode_change_with_the_same_bytes_is_stale(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    _hook(monkeypatch, lambda: target.chmod(0o444))
    code, _, _ = accept(capsys, target)
    assert (code, target.read_text(), row(db)["state"]) == (20, PRE, "stale")


def test_a_hard_link_added_is_stale_and_the_link_is_untouched(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    other = target.parent / "alias"
    _hook(monkeypatch, lambda: os.link(target, other))
    code, _, _ = accept(capsys, target)
    assert (code, target.read_text(), other.read_text()) == (20, PRE, PRE)
    assert row(db)["state"] == "stale" and leftovers(target) == ["alias"][:0]


def test_a_symlink_swapped_in_is_stale_and_its_destination_is_untouched(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    elsewhere = target.parent / "elsewhere"
    elsewhere.write_text("keep me\n")

    def swap() -> None:
        target.unlink()
        target.symlink_to(elsewhere)

    _hook(monkeypatch, swap)
    code, _, _ = accept(capsys, target)
    assert code == 20 and elsewhere.read_text() == "keep me\n" and target.is_symlink()
    assert row(db)["state"] == "stale"


def test_a_directory_swapped_for_a_link_is_stale(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    moved = target.parent.with_name("moved")
    decoy = target.parent.with_name("decoy")
    decoy.mkdir()
    (decoy / target.name).write_text(PRE)

    def swap() -> None:
        target.parent.rename(moved)
        target.parent.symlink_to(decoy)

    _hook(monkeypatch, swap)
    code, _, _ = accept(capsys, target)
    assert code == 20 and (decoy / target.name).read_text() == PRE
    assert (moved / target.name).read_text() == PRE


def test_a_rename_style_writer_during_the_exchange_is_caught_and_exchanged_back(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    real = gateway.rename_exchange_at
    theirs = target.parent / "theirs"
    theirs.write_text("their save\n")

    def racing(dir_fd: int, first: str, second: str) -> None:
        if theirs.exists():  # a competing save lands just before our exchange (once)
            os.rename(theirs, target)
        real(dir_fd, first, second)

    monkeypatch.setattr(gateway, "rename_exchange_at", racing)
    code, _, _ = accept(capsys, target)
    assert code == 20
    assert target.read_text() == "their save\n"  # their file is back where it was
    assert row(db)["state"] == "stale" and leftovers(target) == [] and applies(db) == []


def test_an_in_place_write_during_the_exchange_is_caught(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    real = gateway.rename_exchange_at

    def racing(dir_fd: int, first: str, second: str) -> None:
        if "late" not in target.read_text():
            with open(target, "a") as handle:  # the same inode, written in place
                handle.write("late edit\n")
        real(dir_fd, first, second)

    monkeypatch.setattr(gateway, "rename_exchange_at", racing)
    code, _, _ = accept(capsys, target)
    assert (code, target.read_text()) == (20, PRE + "late edit\n")
    assert row(db)["state"] == "stale"


# --- the weaker fallback and the platform ------------------------------------------------------


@pytest.mark.parametrize("how", ["no_platform_support", "filesystem_refuses"])
def test_the_fallback_applies_and_says_weaker_apply_guarantee(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    if how == "no_platform_support":
        monkeypatch.setattr(gateway, "exchange_supported", lambda: False)
    else:

        def refuse(_fd: int, _a: str, _b: str) -> None:
            raise OSError(errno.EINVAL, "no exchange here")

        monkeypatch.setattr(gateway, "rename_exchange_at", refuse)
    ready(db, target)
    h = expected_plan(target).sha256()
    if how == "no_platform_support":  # the review shows the warning, so the plan digest binds it
        code, out, _ = run(capsys, "--json", "accept", "--dry-run", *HUMAN, PID)
        assert "weaker_apply_guarantee" in json.loads(out)["warnings"]
    code, out, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 0
    doc = json.loads(out)
    assert_valid(doc, "cli/accept.json")
    assert "weaker_apply_guarantee" in doc["warnings"]
    assert target.read_text() == POST and leftovers(target) == []
    assert row(db)["state"] == "applied"


def test_the_fallback_keeps_bytes_written_into_the_replaced_file(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "exchange_supported", lambda: False)
    ready(db, target)
    real = gateway.rename_at

    def racing(dir_fd: int, a: str, b: str) -> None:
        if b == target.name:
            with open(target, "a") as handle:  # an editor with the old file open saves in place
                handle.write("kept\n")
        real(dir_fd, a, b)

    monkeypatch.setattr(gateway, "rename_at", racing)
    h = expected_plan(target).sha256()
    # The identity is the confirmed one: the in-place write is invisible until after the rename.
    code, out, err = run(capsys, "--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 0 and target.read_text() == POST
    orphans = [n for n in os.listdir(target.parent) if n.startswith(apply.ORPHAN_PREFIX)]
    assert len(orphans) == 1
    assert (target.parent / orphans[0]).read_text() == PRE + "kept\n"
    assert "orphan" in err


def test_validate_reports_the_weaker_guarantee(monkeypatch: pytest.MonkeyPatch) -> None:
    from self_improve import validatechecks

    rule = next(r for r in validatechecks._WARNINGS if r.__name__ == "_weaker_apply_guarantee")
    ctx: Any = None
    monkeypatch.setattr(gateway, "exchange_supported", lambda: False)
    assert list(rule(ctx)) == ["weaker_apply_guarantee"]
    monkeypatch.setattr(gateway, "exchange_supported", lambda: True)
    assert list(rule(ctx)) == []


# --- I/O failures ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "err"),
    [
        ("write_all", errno.ENOSPC),
        ("fsync_fd", errno.EIO),
        ("fchmod_fd", errno.EPERM),
        ("create_excl_at", errno.EROFS),
        ("rename_exchange_at", errno.EXDEV),
        ("create_excl_at", errno.EDQUOT),
    ],
)
def test_an_io_failure_before_the_swap_is_write_failed_and_leaves_the_file(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    err: int,
) -> None:
    ready(db, target)
    real = getattr(gateway, name)
    armed = {"on": False}

    def fail(*args: Any, **kw: Any) -> Any:
        if not armed["on"]:
            return real(*args, **kw)
        raise OSError(err, "injected")

    copy = apply.store_pre_image

    def after_copy(*args: Any) -> None:
        copy(*args)  # the pre-image copy runs first and succeeds; only the target sequence fails
        armed["on"] = True

    monkeypatch.setattr(apply, "store_pre_image", after_copy)
    monkeypatch.setattr(gateway, name, fail)
    code = accept(capsys, target)[0]
    assert code == 12
    assert target.read_text() == PRE and leftovers(target) == [] and applies(db) == []
    assert row(db)["state"] == "failed" and row(db)["reason"] == "write_failed"
    assert [r["result"] for r in audit_records(db)] == ["attempted", "failed"]
    assert not (db.path.parent / "backups" / PID).exists()  # removed on failed


def test_a_pre_image_failure_writes_nothing_to_the_target(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def fail(*_a: Any) -> None:
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(gateway, "rename_at", fail)  # the copy's rename
    code, _, _ = accept(capsys, target)
    assert code == 12 and target.read_text() == PRE and leftovers(target) == []
    assert row(db)["state"] == "failed"
    folder = db.path.parent / "backups" / PID
    assert not folder.exists() or os.listdir(folder) == []


def test_a_corrupt_pre_image_read_back_is_write_failed(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    real = gateway.read_nofollow_below

    def lying(root: str, parts: tuple[str, ...], cap: int) -> gateway.FileRead:
        found = real(root, parts, cap)
        return gateway.FileRead(b"x" * len(found.data), found.mode, found.uid, True, False)

    monkeypatch.setattr(gateway, "read_nofollow_below", lying)
    code, _, _ = accept(capsys, target)
    assert code == 12 and target.read_text() == PRE


def test_a_signal_mid_write_releases_the_lease_and_recovery_settles_it(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)

    def signalled(*_a: Any) -> None:
        raise sigexit.SignalExit(143)

    monkeypatch.setattr(apply, "store_pre_image", signalled)
    h = expected_plan(target).sha256()
    assert cli.main(["--json", "accept", "--yes", "--expect-plan", h, *HUMAN, PID]) == 143
    capsys.readouterr()
    assert db.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    assert len(applies(db)) == 1 and target.read_text() == PRE
    report = apply.recover(db, state_dir(db))
    assert [r["result"] for r in report.recovered] == ["failed"]
    assert row(db)["state"] == "failed" and applies(db) == []


# --- sequence-level behaviour with a hand-made identity -----------------------------------------


def _sequence(db: store.Store, path: Path, mode: int | None = None) -> tuple[apply.Sequence, Any]:
    from self_improve import targets

    if mode is not None:
        path.chmod(mode)
    info = path.stat()
    identity = targets.FileIdentity(
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_size, sha(path.read_bytes())
    )
    intent = apply.Intent(
        attempt_id=audit.new_attempt_id(),
        proposal_id=PID,
        action="accept",
        target_path=str(path),
        parent=str(path.parent),
        pre_sha256=identity.sha256,
        post_sha256=sha(POST),
        temp_name=apply.new_temp_name(),
        backup_path=None,
        audit_offset=0,
        created_at="2026-06-10T12:00:00Z",
    )
    if db.conn.execute("SELECT 1 FROM proposals WHERE id = ?", (PID,)).fetchone() is None:
        ready(db, path)
    apply._insert_intent(db, intent)
    return apply.Sequence(db, intent, identity, POST.encode(), lambda: None), intent


def test_a_read_only_file_is_replaced_and_keeps_its_mode(db: store.Store, target: Path) -> None:
    seq, _ = _sequence(db, target, 0o444)
    seq.run()
    assert target.read_text() == POST and stat.S_IMODE(target.stat().st_mode) == 0o444
    assert leftovers(target) == []


def test_setuid_target_bits_are_refused(db: store.Store, target: Path) -> None:
    seq, _ = _sequence(db, target, 0o4644)
    with pytest.raises(apply.Stale):
        seq.run()
    assert target.read_text() == PRE and leftovers(target) == []


def test_a_temp_name_collision_picks_a_new_name(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, intent = _sequence(db, target)
    (target.parent / intent.temp_name).write_text("someone else's file")
    seq.run()
    assert target.read_text() == POST
    assert (target.parent / intent.temp_name).name != apply.new_temp_name()
    # the colliding file was not ours and stays
    survivors = [n for n in leftovers(target)]
    assert len(survivors) == 1 and survivors[0] != intent.temp_name
    assert (target.parent / survivors[0]).read_text() == "someone else's file"


def test_a_directory_that_cannot_be_written_fails_before_anything(
    db: store.Store, target: Path
) -> None:
    seq, _ = _sequence(db, target)
    target.parent.chmod(0o555)
    try:
        with pytest.raises(apply.Failed):
            seq.run()
    finally:
        target.parent.chmod(0o755)
    assert target.read_text() == PRE


def test_a_partial_write_is_continued(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.write
    calls = {"n": 0}

    def short(fd: int, data: Any) -> int:
        calls["n"] += 1
        return real(fd, bytes(data)[:3])

    monkeypatch.setattr(os, "write", short)
    seq, _ = _sequence(db, target)
    seq.run()
    assert target.read_text() == POST and calls["n"] > 3


def test_a_write_that_makes_no_progress_is_an_error(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "write", lambda _fd, _data: 0)
    seq, _ = _sequence(db, target)
    with pytest.raises(OSError):
        seq.run()
    assert target.read_text() == PRE and leftovers(target) == []


def test_decide() -> None:
    assert apply.decide("p", "a", "p") == "written"
    assert apply.decide("a", "a", "p") == "unchanged"
    assert apply.decide("z", "a", "p") == "changed"
    assert apply.decide(None, "a", "p") == "changed"


# --- fault injection at every primitive call ----------------------------------------------------

PRIMITIVES = (
    "open_root_dir",
    "open_dir_at",
    "open_sync_dir_at",
    "open_sync_dir_path",
    "mkdir_at",
    "create_excl_at",
    "write_all",
    "read_fd_from_start",
    "fchmod_fd",
    "fchown_group_fd",
    "fsync_fd",
    "rename_at",
    "unlink_at",
    "rmdir_at",
    "rename_exchange_at",
    "lstat_at",
    "open_file_at",
    "fstat_fd",
    "read_fd",
    "dir_writable",
    "read_nofollow_below",
    "list_dir_fd",
)


class Crash(BaseException):
    """A simulated kill: nothing below ``execute`` may catch it."""


class Fault:
    """Count the calls to the primitives; raise at the ``n``-th (0: only count)."""

    def __init__(self, n: int, how: Callable[[], BaseException]) -> None:
        self.n, self.how, self.count = n, how, 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in PRIMITIVES:
            monkeypatch.setattr(gateway, name, self._wrap(name, getattr(gateway, name)))

    def _wrap(self, name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kw: Any) -> Any:
            self.count += 1
            if self.count == self.n:
                raise self.how()
            return real(*args, **kw)

        return call


def _confirmed(db: store.Store, path: Path) -> Any:
    from self_improve import applyflow, config, parse, resolve

    cfg = config.load(strict=True)
    ctx = resolve.build_context(cfg)
    state = state_dir(db)
    with db.read() as conn:
        p = applyflow._load(conn, PID)
    derived = applyflow.derive("accept", p, cfg, ctx, state, parse.ParseBudget())
    lease = leases.acquire(db, PID)
    return applyflow.ConfirmedPlan(
        derived=derived,
        confirmed_by="yes",
        allow_sensitive=False,
        db=db,
        state=state,
        lease=lease,
        cfg=cfg,
        actor="human:tester",
        actor_source="flag",
        decision_ids=(),
        stdin_tty=False,
    )


class Inv:
    json = True
    actor = None
    decision_ids: list[str] = []

    def note(self, _text: str) -> None:
        pass

    def say(self, _text: str) -> None:
        pass

    def emit(self, _doc: Any) -> None:
        pass


def _count_calls(db: store.Store, path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    ready(db, path)
    confirmed = _confirmed(db, path)
    fault = Fault(0, lambda: OSError(errno.EIO, "unused"))
    with monkeypatch.context() as m:
        fault.install(m)
        apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
    return fault.count


def _invariants(db: store.Store, path: Path) -> None:
    """Whatever happened, the file is the original or the new bytes, never anything else of ours,
    and the proposal state, the audit pair and the intent row agree."""
    text = path.read_text()
    p = row(db)
    records = audit_records(db)
    results = [r["result"] for r in records]
    if p["state"] == "applied":
        assert text == POST
    if p["state"] == "failed":
        assert text == PRE
    assert text in (PRE, POST) or p["state"] == "stale"
    if applies(db) == [] and records:
        assert results[0] == "attempted" and len(results) == 2
        assert records[1]["attempt_id"] == records[0]["attempt_id"]
    assert not [n for n in leftovers(path) if not n.startswith(apply.ORPHAN_PREFIX)]


def test_a_fault_at_every_primitive_call_leaves_a_consistent_result(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, isolated_environment: Path
) -> None:
    total = _count_calls(db, target, monkeypatch)
    assert total >= 30
    # a fresh target and proposal for each fault
    for n in range(1, total + 1):
        path = isolated_environment / "w" / f"f{n}" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(PRE)
        path.chmod(0o644)
        pid = f"sp-{chr(97 + n // 26)}{chr(97 + n % 26)}ffffff"
        _run_fault(db, path, pid, n, lambda: OSError(errno.EIO, "injected"), monkeypatch)


def _run_fault(
    db: store.Store,
    path: Path,
    pid: str,
    n: int,
    how: Callable[[], BaseException],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from . import test_accept

    monkeypatch.setattr(test_accept, "PID", pid)
    test_accept.ready(db, path, pid)
    confirmed = _confirmed_for(db, path, pid)
    fault = Fault(n, how)
    crashed = False
    with monkeypatch.context() as m:
        fault.install(m)
        try:
            apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
        except Crash:
            crashed = True
        except CliError:
            pass
    leases.release(db, confirmed.lease)
    if crashed:
        apply.recover(db, state_dir(db))
    else:
        apply.recover(db, state_dir(db))  # idempotent when nothing is left
    p = db.conn.execute("SELECT state FROM proposals WHERE id = ?", (pid,)).fetchone()[0]
    text = path.read_text()
    left = [n2 for n2 in os.listdir(path.parent) if n2.startswith(".si-")]
    assert not [n2 for n2 in left if not n2.startswith(apply.ORPHAN_PREFIX)], (n, left)
    assert text in (PRE, POST) or p == "stale", (n, text)
    if p == "applied":
        assert text == POST, n
    if p == "failed":
        assert text == PRE, n
    assert db.conn.execute("SELECT COUNT(*) FROM applies").fetchone()[0] == 0, n
    mine = [r for r in audit.read(0) if r["inputs"]["proposal_id"] == pid]
    if mine:
        assert [r["result"] for r in mine][0] == "attempted" and len(mine) == 2, (n, mine)


def _confirmed_for(db: store.Store, path: Path, pid: str) -> Any:
    from self_improve import applyflow, config, parse, resolve

    cfg = config.load(strict=True)
    ctx = resolve.build_context(cfg)
    with db.read() as conn:
        p = applyflow._load(conn, pid)
    derived = applyflow.derive("accept", p, cfg, ctx, state_dir(db), parse.ParseBudget())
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


def test_a_crash_at_every_primitive_call_is_recovered(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, isolated_environment: Path
) -> None:
    total = _count_calls(db, target, monkeypatch)
    for n in range(1, total + 1):
        path = isolated_environment / "w" / f"c{n}" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(PRE)
        path.chmod(0o644)
        pid = f"sp-{chr(97 + n // 26)}{chr(97 + n % 26)}cccccc"
        _run_fault(db, path, pid, n, Crash, monkeypatch)


# --- the five kill points against the outcome table ----------------------------------------------


def _crash_at(
    monkeypatch: pytest.MonkeyPatch, point: int, db: store.Store, path: Path, capsys: Any
) -> Any:
    ready(db, path)
    confirmed = _confirmed(db, path)

    def die(*_a: Any, **_k: Any) -> Any:
        raise Crash

    with monkeypatch.context() as m:
        # A real kill runs no ``finally``: the in-process cleanup must not mask what recovery sees.
        m.setattr(apply, "settle_temp", lambda *_a: 0)
        m.setattr(apply.Sequence, "_drop_unexchanged_temp", lambda *_a: None)
        if point == 1:  # after the intent insert, before the attempted record
            m.setattr(audit.Pending, "attempted", die)
        elif point == 2:  # after attempted, before the pre-image copy
            m.setattr(apply, "store_pre_image", die)
        elif point == 3:  # after the pre-image copy, before anything is written to the target
            m.setattr(apply.Sequence, "run", die)
        elif point == 4:  # after the exchange, before the old file is removed
            m.setattr(apply.Sequence, "_remove_old", die)
        else:  # after the outcome record, before the state change
            m.setattr(apply, "_commit_outcome", die)
        with pytest.raises(Crash):
            apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
    leases.release(db, confirmed.lease)
    return confirmed


@pytest.mark.parametrize(
    ("point", "state", "text", "records", "backup"),
    [
        (1, "failed", PRE, [], False),
        (2, "failed", PRE, ["attempted", "failed"], False),
        (3, "failed", PRE, ["attempted", "failed"], False),
        (4, "applied", POST, ["attempted", "applied"], True),
        (5, "applied", POST, ["attempted", "applied"], True),
    ],
)
def test_recovery_of_each_kill_point_follows_the_outcome_table(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: int,
    state: str,
    text: str,
    records: list[str],
    backup: bool,
) -> None:
    _crash_at(monkeypatch, point, db, target, capsys)
    fired: list[str] = []
    monkeypatch.setattr(apply, "pre_accept_hook", lambda *_a: (fired.append("pre"), ())[1])
    monkeypatch.setattr(apply, "post_accept_hook", lambda *_a: fired.append("post"))
    report = apply.recover(db, state_dir(db))
    assert fired == []  # recovery fires no hooks
    assert len(report.recovered) == 1 and applies(db) == []
    assert (row(db)["state"], target.read_text()) == (state, text)
    assert row(db)["reason"] == ("write_failed" if state == "failed" else None)
    found = audit_records(db)
    assert [r["result"] for r in found] == records
    if point in (2, 3, 4):
        assert (
            found[1].get("recovered") is True and found[0]["attempt_id"] == found[1]["attempt_id"]
        )
    if point == 5:
        assert "recovered" not in found[1]  # the live outcome record was already there
    assert leftovers(target) == []
    assert (db.path.parent / "backups" / PID / "pre").exists() is backup
    # idempotent
    assert apply.recover(db, state_dir(db)).recovered == []


def test_recovery_logs_the_recovered_record_hash_only(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    apply.recover(db, state_dir(db))
    lines = [
        json.loads(x)
        for x in (db.path.parent / "log.jsonl").read_text().splitlines()
        if json.loads(x).get("event") == "recovered" or "apply_action" in x
    ]
    assert lines and lines[0]["result"] == "applied" and lines[0]["apply_action"] == "accept"
    assert PRE not in (db.path.parent / "log.jsonl").read_text()


def test_recovery_never_overwrites_a_later_edit(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    target.write_text("the user kept editing\n")
    apply.recover(db, state_dir(db))
    assert target.read_text() == "the user kept editing\n"
    assert row(db)["state"] == "stale"
    assert [r["result"] for r in audit_records(db)] == ["attempted", "stale"]
    assert (db.path.parent / "backups" / PID / "pre").exists()  # kept on stale
    assert leftovers(target) == []  # the swapped-out original was ours and is gone


def test_an_unaccounted_temp_file_is_renamed_to_an_orphan_never_deleted(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    (name,) = [n for n in os.listdir(target.parent) if n.startswith(".si-")]
    (target.parent / name).write_text("an editor saved here\n")  # no longer what we wrote
    apply.recover(db, state_dir(db))
    orphans = [n for n in os.listdir(target.parent) if n.startswith(apply.ORPHAN_PREFIX)]
    assert len(orphans) == 1 and name not in os.listdir(target.parent)
    assert (target.parent / orphans[0]).read_text() == "an editor saved here\n"
    # prune never removes it
    from self_improve.config import load

    windows = retention.Windows(proposals=0, backups=0, open=0)
    del load
    retention.run(db, windows, None, decision_ids=[])
    assert (target.parent / orphans[0]).exists()


def test_a_foreign_empty_name_with_a_recorded_temp_inode_is_kept(
    db: store.Store, target: Path
) -> None:
    seq, intent = _sequence(db, target)
    (target.parent / intent.temp_name).write_text("")
    intent.temp_ino = 1  # we recorded an inode: an empty file is not covered by the null rule
    fd = gateway.open_sync_dir_path(str(target.parent))
    try:
        assert apply.settle_temp(fd, intent) == 0
    finally:
        gateway.close_fd(fd)
    assert any(n.startswith(apply.ORPHAN_PREFIX) for n in os.listdir(target.parent))
    del seq


def test_an_empty_temp_with_no_recorded_inode_is_unlinked(db: store.Store, target: Path) -> None:
    _seq, intent = _sequence(db, target)
    (target.parent / intent.temp_name).write_text("")
    fd = gateway.open_sync_dir_path(str(target.parent))
    try:
        assert apply.settle_temp(fd, intent) == 1
    finally:
        gateway.close_fd(fd)
    assert leftovers(target) == []


def test_settle_leaves_a_link_and_a_directory_alone(db: store.Store, target: Path) -> None:
    _seq, intent = _sequence(db, target)
    (target.parent / intent.temp_name).symlink_to(target)
    fd = gateway.open_sync_dir_path(str(target.parent))
    try:
        assert apply.settle_temp(fd, intent) == 0
    finally:
        gateway.close_fd(fd)
    assert (target.parent / intent.temp_name).is_symlink() and target.read_text() == PRE


def test_a_row_with_a_live_lease_is_left_alone(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    confirmed = _crash_at(monkeypatch, 4, db, target, capsys)
    live = leases.acquire(db, PID)
    report = apply.recover(db, state_dir(db))
    assert report.pending == 1 and report.recovered == [] and len(applies(db)) == 1
    leases.release(db, live)
    del confirmed
    assert len(apply.recover(db, state_dir(db)).recovered) == 1


def test_a_busy_target_lock_skips_the_row_with_recovery_busy(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    monkeypatch.setattr(apply, "RECOVERY_LOCK_WAIT", 0.05)
    with statedir.target_lock(state_dir(db), str(target)):
        report = apply.recover(db, state_dir(db))
    assert report.busy == 1 and report.warnings == ["recovery_busy"] and len(applies(db)) == 1
    assert row(db)["state"] == "ready"


def test_a_tampered_row_is_left_alone_and_keeps_blocking(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    db.conn.execute("UPDATE applies SET temp_name = '../../etc/passwd'")
    db.conn.commit()
    report = apply.recover(db, state_dir(db))
    assert report.stuck == 1 and report.recovered == [] and len(applies(db)) == 1


def test_accept_recovers_a_crashed_apply_first(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    code, out, _ = run(capsys, "--json", "accept", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert row(db)["state"] == "applied" and applies(db) == []
    assert code == 10  # already applied: exit 10, decided after the recovery settled it


def test_a_dry_run_does_not_recover_and_reports_already_running(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    code, _, _ = run(capsys, "--json", "accept", "--dry-run", *HUMAN, PID)
    assert code == 20 and len(applies(db)) == 1 and row(db)["state"] == "ready"


def test_prune_recovers_and_reports_it(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    code, out, _ = run(capsys, "--json", "prune")
    assert code == 0
    doc = json.loads(out)
    assert_valid(doc, "cli/prune.json")
    assert doc["recoveries"][0]["kind"] == "apply" and doc["recoveries"][0]["result"] == "applied"
    assert doc["removed"]["temp_files"] == 1


def test_apply_makes_no_direct_file_or_os_call() -> None:
    """Every syscall of the write sequence goes through ``gateway`` (a fault can be injected at
    any step): ``apply.py`` holds no call to ``open``, ``os.*`` or ``shutil.*``."""
    import ast

    tree = ast.parse(Path(apply.__file__).read_text())
    direct = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in ("open", "__import__"):
                direct.append(func.id)
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in ("os", "shutil", "subprocess")
            ):
                direct.append(f"{func.value.id}.{func.attr}")
    assert direct == []


# --- the swapped-out check, the temp file's owner and group, the re-verify (review round 1) -----


def _race_exchange(monkeypatch: pytest.MonkeyPatch, before: Callable[[], object]) -> None:
    """Run ``before`` once, right before the first exchange (after the re-verify)."""
    real = gateway.rename_exchange_at
    done = {"n": 0}

    def racing(dir_fd: int, first: str, second: str) -> None:
        if not done["n"]:
            done["n"] = 1
            before()
        real(dir_fd, first, second)

    monkeypatch.setattr(gateway, "rename_exchange_at", racing)


def _count_exchanges(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real = gateway.rename_exchange_at
    calls: list[int] = []

    def counting(dir_fd: int, first: str, second: str) -> None:
        calls.append(1)
        real(dir_fd, first, second)

    monkeypatch.setattr(gateway, "rename_exchange_at", counting)
    return calls


def test_an_unreadable_file_renamed_over_the_target_is_exchanged_back(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    theirs = target.parent / "theirs"
    theirs.write_text("their save\n")
    theirs.chmod(0)
    _race_exchange(monkeypatch, lambda: os.rename(theirs, target))
    code, _, _ = accept(capsys, target)
    target.chmod(0o644)
    assert (code, target.read_text()) == (20, "their save\n")
    assert row(db)["state"] == "stale" and leftovers(target) == [] and applies(db) == []


def test_a_hard_link_added_in_the_window_is_stale(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    other = target.parent / "alias"
    _race_exchange(monkeypatch, lambda: os.link(target, other))
    code, _, _ = accept(capsys, target)
    assert (code, target.read_text(), other.read_text()) == (20, PRE, PRE)
    assert row(db)["state"] == "stale" and leftovers(target) == []


def test_a_mode_change_in_the_window_is_stale_and_kept(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    _race_exchange(monkeypatch, lambda: target.chmod(0o600))
    code, _, _ = accept(capsys, target)
    assert (code, target.read_text()) == (20, PRE)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert row(db)["state"] == "stale" and leftovers(target) == []


def test_the_same_bytes_in_another_inode_is_stale(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    theirs = target.parent / "theirs"
    theirs.write_text(PRE)
    theirs.chmod(0o644)
    ino = theirs.stat().st_ino
    _race_exchange(monkeypatch, lambda: os.rename(theirs, target))
    code, _, _ = accept(capsys, target)
    assert (code, target.read_text(), target.stat().st_ino) == (20, PRE, ino)
    assert row(db)["state"] == "stale" and leftovers(target) == []


class _Gid:
    """A ``stat_result`` stand-in that reports another group."""

    def __init__(self, real: os.stat_result, gid: int) -> None:
        self._real, self.st_gid = real, gid

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _lying_group(monkeypatch: pytest.MonkeyPatch, path: Path) -> int:
    """Make the verified target report a group other than the temporary file's; returns it."""
    info = path.stat()
    other = info.st_gid + 1
    real = gateway.fstat_fd

    def lying(fd: int) -> Any:
        found = real(fd)
        return _Gid(found, other) if found.st_ino == info.st_ino else found

    monkeypatch.setattr(gateway, "fstat_fd", lying)
    return other


def test_the_group_is_carried_before_the_mode(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, _ = _sequence(db, target, 0o640)
    other = _lying_group(monkeypatch, target)
    calls: list[tuple[str, int]] = []
    real_chmod = gateway.fchmod_fd

    def chmod(fd: int, mode: int) -> None:
        calls.append(("chmod", mode))
        real_chmod(fd, mode)

    monkeypatch.setattr(gateway, "fchown_group_fd", lambda _fd, gid: calls.append(("chown", gid)))
    monkeypatch.setattr(gateway, "fchmod_fd", chmod)
    seq.run()
    assert calls == [("chown", other), ("chmod", 0o640)]  # chown clears the bits it may not keep


def test_a_group_we_are_not_in_is_left_and_the_write_goes_on(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, _ = _sequence(db, target)
    _lying_group(monkeypatch, target)

    def refuse(_fd: int, _gid: int) -> None:
        raise PermissionError(errno.EPERM, "not in that group")

    monkeypatch.setattr(gateway, "fchown_group_fd", refuse)
    seq.run()
    assert target.read_text() == POST and leftovers(target) == []


def test_the_reverify_catches_a_hard_link_before_any_exchange(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, _ = _sequence(db, target)
    exchanges = _count_exchanges(monkeypatch)
    seq.keep = lambda: os.link(target, target.parent / "alias")
    with pytest.raises(apply.Stale):
        seq.run()
    assert exchanges == [] and target.read_text() == PRE and leftovers(target) == []


def test_the_reverify_catches_other_bytes_with_the_same_size_and_mtime(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, _ = _sequence(db, target)
    exchanges = _count_exchanges(monkeypatch)
    info = target.stat()

    def tamper() -> None:
        target.write_text(PRE.replace("Always", "Alwayz"))
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))

    seq.keep = tamper
    with pytest.raises(apply.Stale):
        seq.run()
    assert exchanges == [] and "Alwayz" in target.read_text() and leftovers(target) == []


def test_the_reverify_catches_a_changed_mtime(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, _ = _sequence(db, target)
    exchanges = _count_exchanges(monkeypatch)
    info = target.stat()
    seq.keep = lambda: os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
    with pytest.raises(apply.Stale):
        seq.run()
    assert exchanges == [] and target.read_text() == PRE and leftovers(target) == []


def test_the_directory_is_synced_before_the_first_write(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq, _ = _sequence(db, target)
    created: list[str] = []
    real_create, real_fsync = gateway.create_excl_at, gateway.fsync_fd
    monkeypatch.setattr(
        gateway, "create_excl_at", lambda *a: (created.append(a[1]), real_create(*a))[1]
    )

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "the directory cannot sync")
        real_fsync(fd)

    monkeypatch.setattr(gateway, "fsync_fd", fsync)
    with pytest.raises(OSError):
        seq.run()
    assert created == [] and target.read_text() == PRE and leftovers(target) == []


# --- the outcome record of a completed write ---------------------------------------------------


def test_a_save_right_after_the_swap_does_not_change_what_is_recorded(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    real = gateway.fsync_fd
    state = {"hit": False}

    def editor_saves(fd: int) -> None:
        real(fd)
        if (target.parent / "SKILL.md").read_text() == POST and not state["hit"]:
            state["hit"] = True  # the last fsync of the sequence: the swap is done
            target.write_text(POST + "an editor save\n")

    monkeypatch.setattr(gateway, "fsync_fd", editor_saves)
    code, _, _ = accept(capsys, target)
    assert code == 0 and state["hit"]
    p = row(db)
    assert (p["state"], p["target_sha256"], p["target_size"]) == ("applied", sha(POST), len(POST))


def test_a_target_removed_after_the_write_still_records_the_written_hash(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    real = apply.current_state

    def gone(path: str) -> Any:
        target.unlink()
        return real(path)

    monkeypatch.setattr(apply, "current_state", gone)
    code, _, _ = accept(capsys, target)
    assert code == 0
    p = row(db)
    assert (p["state"], p["target_sha256"], p["target_size"]) == ("applied", sha(POST), len(POST))


# --- recovery: validation, containment, recorded outcomes --------------------------------------

OTHER = "sp-bbbbbbbb"


def _crash_other(
    db: store.Store, monkeypatch: pytest.MonkeyPatch, path: Path, pid: str = OTHER
) -> None:
    """A second proposal crashed after the exchange (kill point 4)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PRE)
    path.chmod(0o644)
    ready(db, path, pid)
    confirmed = _confirmed_for(db, path, pid)

    def die(*_a: Any, **_k: Any) -> Any:
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(apply, "settle_temp", lambda *_a: 0)
        m.setattr(apply.Sequence, "_drop_unexchanged_temp", lambda *_a: None)
        m.setattr(apply.Sequence, "_remove_old", die)
        with pytest.raises(Crash):
            apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
    leases.release(db, confirmed.lease)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("audit_offset", -1),
        ("audit_offset", "x"),
        ("audit_offset", 10**9),
        ("target_ino", -1),
        ("temp_ino", "x"),
        ("target_dev", -3),
    ],
)
def test_a_row_with_bad_numbers_is_stuck_and_the_others_still_recover(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_environment: Path,
    column: str,
    value: object,
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    _crash_other(db, monkeypatch, isolated_environment / "w" / "other" / "SKILL.md")
    db.conn.execute(f"UPDATE applies SET {column} = ? WHERE proposal_id = ?", (value, PID))
    db.conn.commit()
    code, out, _ = run(capsys, "--json", "prune")
    assert code == 0
    doc = json.loads(out)
    assert [r["proposal_id"] for r in doc["recoveries"]] == [OTHER]
    assert [r[0] for r in db.conn.execute("SELECT proposal_id FROM applies")] == [PID]


def test_an_error_while_settling_one_row_leaves_it_stuck_and_recovery_goes_on(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_environment: Path,
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    _crash_other(db, monkeypatch, isolated_environment / "w" / "other" / "SKILL.md")
    (name,) = [n for n in os.listdir(target.parent) if n.startswith(".si-")]
    (target.parent / name).write_text("an editor saved here\n")  # it must be moved aside
    target.parent.chmod(0o555)  # ... which this directory refuses
    try:
        report = apply.recover(db, state_dir(db))
    finally:
        target.parent.chmod(0o755)
    assert report.stuck == 1 and [r["proposal_id"] for r in report.recovered] == [OTHER]
    assert [r[0] for r in db.conn.execute("SELECT proposal_id FROM applies")] == [PID]
    assert [r["proposal_id"] for r in apply.recover(db, state_dir(db)).recovered] == [PID]


def test_recovery_keeps_the_state_of_an_outcome_record_that_exists(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 5, db, target, capsys)  # the applied record is written
    target.write_text("the user kept editing\n")
    apply.recover(db, state_dir(db))
    assert row(db)["state"] == "applied"
    assert [r["result"] for r in audit_records(db)] == ["attempted", "applied"]
    assert target.read_text() == "the user kept editing\n"


def test_recovery_works_from_the_row_as_it_is_under_the_lease(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    real = leases.acquire

    def acquire_then_change(d: store.Store, object_id: str, *a: Any, **k: Any) -> Any:
        lease = real(d, object_id, *a, **k)
        d.conn.execute("UPDATE applies SET pre_sha256 = ?, post_sha256 = ?", (sha(POST), sha(PRE)))
        d.conn.commit()
        return lease

    monkeypatch.setattr(leases, "acquire", acquire_then_change)
    report = apply.recover(db, state_dir(db))
    assert [r["result"] for r in report.recovered] == ["failed"]  # decided from the fresh row


def test_a_row_settled_meanwhile_is_not_touched(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    real = leases.acquire

    def acquire_then_delete(d: store.Store, object_id: str, *a: Any, **k: Any) -> Any:
        lease = real(d, object_id, *a, **k)
        d.conn.execute("DELETE FROM applies")
        d.conn.commit()
        return lease

    monkeypatch.setattr(leases, "acquire", acquire_then_delete)
    report = apply.recover(db, state_dir(db))
    assert report.recovered == [] and report.stuck == 0 and row(db)["state"] == "ready"


def test_a_failed_apply_removes_every_entry_of_the_pre_image_folder(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 2, db, target, capsys)
    folder = db.path.parent / "backups" / PID
    folder.mkdir(parents=True, mode=0o700)
    (folder / ".tmp-0123456789abcdef").write_bytes(b"a partial copy")  # a kill during the copy
    apply.recover(db, state_dir(db))
    assert row(db)["state"] == "failed" and not folder.exists()


# --- reporting ---------------------------------------------------------------------------------


def test_text_mode_accept_prints_the_weaker_guarantee_note(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_fd: int, _a: str, _b: str) -> None:
        raise OSError(errno.EINVAL, "no exchange here")

    monkeypatch.setattr(gateway, "rename_exchange_at", refuse)
    ready(db, target)
    h = expected_plan(target).sha256()
    code, _, err = run(capsys, "accept", "--yes", "--expect-plan", h, *HUMAN, PID)
    assert code == 0 and "warning: weaker_apply_guarantee" in err


def test_a_stuck_row_is_reported_by_accept_and_prune(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    db.conn.execute("UPDATE applies SET temp_name = '../../etc/passwd'")
    db.conn.commit()
    code, _, err = run(capsys, "--json", "accept", "--yes", "--expect-plan", "a" * 64, *HUMAN, PID)
    assert code == 20 and "stuck" in err and "manual attention" in err
    code, _, err = run(capsys, "--json", "prune")
    assert code == 0 and "stuck" in err and "manual attention" in err
    code, _, err = run(capsys, "--json", "prune", "--dry-run")
    assert "stuck" not in err  # a dry run recovers nothing and says nothing


# --- real processes (``-m process``): a real kill and a real racing writer -----------------------


@pytest.mark.process
@pytest.mark.parametrize(("point", "state"), [(1, "failed"), (2, "failed"), (4, "applied")])
def test_a_real_kill_is_recovered(
    db: store.Store, target: Path, point: int, state: str, isolated_environment: Path
) -> None:
    ready(db, target)
    child = os.fork()
    if child == 0:  # the child dies by os._exit at the chosen point: no finally, no cleanup
        code = 0
        try:
            with store.open_store() as cdb:
                confirmed = _confirmed(cdb, target)

                def die(*_a: Any, **_k: Any) -> Any:
                    os._exit(9)

                if point == 1:
                    audit.Pending.attempted = die  # type: ignore[method-assign]
                elif point == 2:
                    apply.store_pre_image = die
                else:
                    apply.Sequence._remove_old = die  # type: ignore[method-assign]
                apply.apply_confirmed(confirmed, Inv())  # type: ignore[arg-type]
        except BaseException:
            code = 1
        os._exit(code)
    _, status = os.waitpid(child, 0)
    assert os.WEXITSTATUS(status) == 9
    db.conn.execute("UPDATE leases SET expires_at = '2000-01-01T00:00:00.000000Z'")
    db.conn.commit()
    report = apply.recover(db, state_dir(db))
    assert len(report.recovered) == 1
    assert row(db)["state"] == state and applies(db) == [] and leftovers(target) == []


@pytest.mark.process
def test_a_competing_rename_writer_never_loses_a_save(
    db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real second process renames its own file over the target inside the window between the
    re-verify and the exchange. A handshake forces the window: just before the exchange the
    parent creates ``go`` in the directory and waits; the child renames when it sees ``go``.
    Every attempt must end ``stale`` with the other process's save in place; without the
    swapped-out check the exchange would take their file away and this fails."""
    attempts = 3
    paths = []
    for i in range(attempts):
        path = isolated_environment / "race" / f"d{i}" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(PRE)
        path.chmod(0o644)
        paths.append(path)
    child = os.fork()
    if child == 0:  # renames once per directory when it sees ``go``; gives up after 20 s
        deadline = gateway.monotonic() + 20.0
        pending = list(paths)
        while pending and gateway.monotonic() < deadline:
            for path in list(pending):
                if (path.parent / "go").exists():
                    alt = path.parent / "alt"
                    alt.write_text(f"theirs {path.parent.name}\n")
                    os.rename(alt, path)
                    pending.remove(path)
            gateway.sleep(0.001)
        os._exit(0 if not pending else 1)
    real = gateway.rename_exchange_at

    def handshake(dir_fd: int, first: str, second: str) -> None:
        names = os.listdir(dir_fd)
        if "go" not in names:
            fd = os.open("go", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=dir_fd)
            os.close(fd)
            gateway.sleep(0.3)  # the other process renames inside this wait
        real(dir_fd, first, second)

    monkeypatch.setattr(gateway, "rename_exchange_at", handshake)
    outcomes = []
    for path in paths:
        seq, _ = _sequence(db, path)
        try:
            seq.run()
            outcomes.append("applied")
        except apply.Stale:
            outcomes.append("stale")
        assert path.read_text() == f"theirs {path.parent.name}\n"  # their save is never lost
        assert [n for n in os.listdir(path.parent) if n.startswith(".si-")] == []
    _, status = os.waitpid(child, 0)
    assert os.WEXITSTATUS(status) == 0
    assert outcomes == ["stale"] * attempts


def test_recovery_of_a_recorded_written_outcome_records_the_written_hash_after_a_user_edit(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 5, db, target, capsys)
    target.write_text("the user kept editing\n")
    apply.recover(db, state_dir(db))
    after = row(db)
    assert after["state"] == "applied"
    assert after["target_sha256"] == sha(POST)
    assert after["target_size"] == len(POST.encode())


def test_a_store_error_while_recovering_is_raised_not_counted_stuck(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)

    def broken(*_a: Any, **_k: Any) -> Any:
        raise CliError("failed.store_unwritable")

    with monkeypatch.context() as m:
        m.setattr(leases, "acquire", broken)
        with pytest.raises(CliError):
            apply.recover(db, state_dir(db))
    assert len(applies(db)) == 1


def test_a_per_row_failure_is_counted_stuck_and_the_others_go_on(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)
    with monkeypatch.context() as m:
        m.setattr(apply, "_recover_one", lambda *_a: (_ for _ in ()).throw(OSError("io")))
        report = apply.recover(db, state_dir(db))
    assert report.stuck == 1 and report.recovered == []


def test_a_failing_recovered_log_record_never_counts_a_settled_row_stuck(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _crash_at(monkeypatch, 4, db, target, capsys)

    def boom(**_k: Any) -> bool:
        raise OSError(errno.EIO, "injected")

    with monkeypatch.context() as m:
        m.setattr(apply.log, "recovered", boom)
        report = apply.recover(db, state_dir(db))
    assert applies(db) == [] and row(db)["state"] == "applied"
    assert report.stuck == 0 and len(report.recovered) == 1
