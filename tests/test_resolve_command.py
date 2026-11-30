# ruff: noqa: F811, F401
"""``resolve PROPOSAL_ID --target PATH``: give an unresolved proposal its target and draft it."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, hooks, leases, proposals, recovery, store
from self_improve.cli import main
from self_improve.commands import cmd_propose

from . import schemacheck
from .fakes import FakeScript
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    SECRET,
    SIDECARS,
    Step,
    candidate,
    cli,
    fake,
    modes,
    rows,
    set_candidates,
    skill,
    slots,
    step,
    work,
    write_config,
)

HINT = "nothing matches this"


@pytest.fixture
def unresolved(fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> str:
    """The id of an ``unresolved`` proposal for candidate c1 (no target is known)."""
    set_candidates(fake, candidate("c1", HINT))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 0 and doc["proposals"][0]["state"] == "unresolved"
    return str(doc["proposals"][0]["id"])


def resolve(capsys: pytest.CaptureFixture[str], ref: str, *argv: str) -> tuple[int, Any, str]:
    capsys.readouterr()
    code = main(["resolve", ref, *argv, "--json"])
    out = capsys.readouterr()
    text = out.out.strip()
    return code, (json.loads(text) if text else None), out.err


def valid(doc: Any) -> None:
    assert schemacheck.errors(doc, "cli/resolve.json") == []


def state_files() -> dict[str, bytes]:
    """The state directory's files; SQLite's transient read-only sidecars do not count."""
    from .test_propose import state_files as every

    return {k: v for k, v in every().items() if k not in SIDECARS}


def count(sql: str, *params: Any) -> int:
    with store.open_store() as db:
        return int(db.conn.execute(sql, params).fetchone()[0])


def test_a_resolved_proposal_moves_to_the_key_and_is_drafted(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    code, doc, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 0 and doc["id"] == unresolved and doc["state"] == "no_change"
    assert doc["target"]["path"] == str(path) and doc["target"]["tier"] == "ordinary"
    assert doc["source"] == "resolve"
    valid(doc)
    (seen,) = step.seen
    assert seen.row.id == unresolved and seen.resolved.opened.target.text == "# Demo\nBody.\n"
    assert seen.candidate["target_hint"] == HINT  # the stored snapshot, not a retro read
    assert slots() == 1
    key = proposals.dedupe_key(RETRO, "c1", str(path))
    assert count("SELECT count(*) FROM proposals WHERE dedupe_key = ?", key) == 1
    assert count("SELECT count(*) FROM leases") == 0


def test_a_resolved_row_keeps_source_resolve_in_show_and_list_and_on_again(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    code, doc, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 0 and doc["source"] == "resolve"
    assert rows("source") == [("resolve",)]
    for argv, schema in (
        (["show", unresolved, "--json"], "cli/show.json"),
        (["list", "--json"], "cli/list.json"),
    ):
        capsys.readouterr()
        assert main(argv) == 0
        shown = json.loads(capsys.readouterr().out)
        assert schemacheck.errors(shown, schema) == []
    # --again on the same key reuses the prior source ("resolve") through the opener
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--again")
    assert code == 0 and doc["proposals"][0]["id"] != unresolved
    assert sorted(r[0] for r in rows("source")) == ["resolve", "resolve"]


def test_a_prefix_of_the_id_resolves_and_context_files_are_stored(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, other = skill(work), skill(work, "other")
    code, doc, _ = resolve(
        capsys, unresolved[:8], "--target", str(path), "--context-file", str(other)
    )
    assert code == 0 and doc["context_paths"] == [str(other)]
    assert step.seen[0].context[0].path == str(other)


def test_the_plain_output_is_one_escaped_line(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    capsys.readouterr()
    assert main(["resolve", unresolved, "--target", str(path)]) == 0
    assert capsys.readouterr().out.strip() == f"{unresolved} c1 no_change"


@pytest.mark.parametrize("state", ["ready", "failed", "refused", "rejected"])
def test_only_an_unresolved_proposal_can_be_resolved(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    path = skill(work)
    set_candidates(fake, candidate("c1"))
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    target = path
    if state == "refused":
        target = work / ".env"
        target.write_text(SECRET)
    _, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(target))
    pid = doc["proposals"][0]["id"]
    if state == "failed":
        with store.open_store() as db, db.write() as tx:
            tx.execute(
                "UPDATE proposals SET state='failed', reason='interrupted' WHERE id=?", (pid,)
            )
    if state == "rejected":
        assert main(["reject", pid]) == 0
    before = rows("id, state, reason")
    code, out, _ = resolve(capsys, pid, "--target", str(path))
    assert code == 20 and out["error"]["details"] == {
        "reason": "not_ready",
        "state": "ready" if state == "ready" else state,
        "expected": ["unresolved"],
    }
    assert schemacheck.errors(out, "cli/error.json") == []
    assert rows("id, state, reason") == before


def test_a_drafting_proposal_is_not_ready_either(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = skill(work)
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)  # the row stays drafting
    _, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    code, out, _ = resolve(capsys, doc["proposals"][0]["id"], "--target", str(path))
    assert code == 20 and out["error"]["details"]["state"] == "drafting"


def test_an_unknown_id_is_exit_10_and_a_malformed_one_exit_2(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    assert resolve(capsys, "sp-aaaaaaaa", "--target", str(path))[0] == 10
    assert resolve(capsys, "not-an-id", "--target", str(path))[0] == 2


def with_existing(capsys: pytest.CaptureFixture[str], path: Path, unresolved: str) -> str:
    """A proposal for the key (RETRO, c1, path) next to the unresolved row."""
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--again")
    assert code == 0 and doc["proposals"][0]["id"] != unresolved
    return str(doc["proposals"][0]["id"])


def test_an_existing_proposal_for_the_key_is_returned_and_the_old_row_superseded(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    existing = with_existing(capsys, path, unresolved)
    step.seen.clear()
    spent = slots()
    code, out, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 0 and out["id"] == existing
    got = {r[0]: (r[1], r[2]) for r in rows("id, state, reason")}
    assert got[unresolved] == ("rejected", "superseded")
    assert step.seen == [] and slots() == spent
    valid(out)


def test_an_existing_proposal_is_returned_before_the_target_is_read(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    existing = with_existing(capsys, path, unresolved)
    path.write_text(SECRET)  # a target that would now be refused is never read
    code, out, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 0 and out["id"] == existing


def test_the_target_is_never_opened_when_the_key_already_has_a_proposal(
    unresolved: str,
    step: Step,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from self_improve import resolve as resolve_mod

    path = skill(work)
    existing = with_existing(capsys, path, unresolved)
    opened: list[str] = []
    real = resolve_mod.resolve_flag

    def spy(tctx: Any, p: str) -> Any:
        opened.append(p)
        return real(tctx, p)

    monkeypatch.setattr(resolve_mod, "resolve_flag", spy)
    code, out, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 0 and out["id"] == existing
    assert opened == []  # the keyed lookup came first: the target was not read


def test_a_live_proposal_for_the_key_is_already_running_and_changes_nothing(
    unresolved: str,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = skill(work)
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)  # stays drafting, leased
    with_existing(capsys, path, unresolved)
    before = rows("id, state, reason")
    code, out, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 20 and out["error"]["details"]["reason"] == "already_running"
    assert rows("id, state, reason") == before


def test_a_refused_target_is_stored_refused_with_no_slot(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = work / "leaky.md"
    secret.write_text(SECRET)
    code, out, _ = resolve(capsys, unresolved, "--target", str(secret))
    assert code == 20 and out["error"]["details"]["reason"] == "refused_target"
    assert rows("state, reason") == [("refused", "refused_target")]
    assert slots() == 0 and step.seen == []
    assert count("SELECT count(*) FROM leases") == 0


def test_a_missing_target_is_refused_missing(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = resolve(capsys, unresolved, "--target", str(work / "nope.md"))
    assert code == 20 and out["error"]["details"]["rule"] == "missing"
    assert rows("state") == [("refused",)]


def test_a_bad_explicit_context_file_changes_nothing(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    bad = work / "ctx.md"
    bad.write_text(SECRET)
    code, out, _ = resolve(capsys, unresolved, "--target", str(path), "--context-file", str(bad))
    assert code == 20 and out["error"]["details"]["reason"] == "refused_target"
    assert rows("state") == [("unresolved",)] and slots() == 0 and step.seen == []


def test_the_target_cannot_be_its_own_context_file(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    code, out, _ = resolve(capsys, unresolved, "--target", str(path), "--context-file", str(path))
    assert code == 2 and out["error"]["details"]["field"] == "--context-file"
    assert rows("state") == [("unresolved",)]


def test_the_daily_limit_leaves_the_unresolved_row_alone(
    unresolved: str,
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1")
    set_candidates(fake, candidate("c1", HINT), candidate("c2", HINT))
    other = skill(work, "other")
    assert cli(capsys, RETRO, "--candidate", "c2", "--target", str(other))[0] == 0  # the slot
    path = skill(work)
    code, out, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 20 and out["error"]["details"]["reason"] == "daily_limit"
    assert dict(rows("id, state"))[unresolved] == "unresolved" and slots() == 1
    assert len(step.seen) == 1  # only the other candidate's draft


def test_recovery_runs_first_and_never_under_dry_run(
    unresolved: str,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []
    real = recovery.recover_all

    def spy(*a: Any, **k: Any) -> Any:
        calls.append("recover")
        assert not step.seen  # before any draft
        return real(*a, **k)

    monkeypatch.setattr(recovery, "recover_all", spy)
    path = skill(work)
    assert resolve(capsys, unresolved, "--target", str(path), "--dry-run")[0] == 0
    assert calls == []
    assert resolve(capsys, unresolved, "--target", str(path))[0] == 0
    assert calls == ["recover"]


def test_resolve_never_reads_the_retro(
    unresolved: str, step: Step, work: Path, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = len(fake.calls("session-audit"))
    path = skill(work)
    assert resolve(capsys, unresolved, "--target", str(path))[0] == 0
    assert len(fake.calls("session-audit")) == seen  # no retro show, no retro list, no version


def test_the_pre_draft_hook_runs_for_a_resolved_draft_and_can_veto(
    unresolved: str,
    step: Step,
    work: Path,
    fake_shell: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(Path(os.environ["HOME"]), 'hooks:\n  pre-draft:\n    - cmd: "exit 1"\n')
    path = skill(work)
    code, out, _ = resolve(capsys, unresolved, "--target", str(path))
    assert code == 11 and out["error"]["details"]["reason"] == "hook_vetoed"
    assert rows("state, reason") == [("failed", "hook_vetoed")]
    assert slots() == 1 and step.seen == []


def test_a_model_step_failure_is_that_commands_error(
    unresolved: str, work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from self_improve.errors import CliError

    def failing(prepared: Any) -> None:
        with prepared.db.write() as tx:
            proposals.transition(
                tx, prepared.row.id, "draft_failed", lease=prepared.lease, reason="no_artifact"
            )
        leases.release(prepared.db, prepared.lease)
        raise CliError("failed.no_artifact")

    monkeypatch.setattr(cmd_propose, "model_step", failing)
    code, out, _ = resolve(capsys, unresolved, "--target", str(skill(work)))
    assert code == 12 and out["error"]["details"]["reason"] == "no_artifact"
    assert rows("state, reason") == [("failed", "no_artifact")]


def test_an_unexpected_error_in_the_model_step_fails_the_row(
    unresolved: str, work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: 1 / 0)
    code, out, _ = resolve(capsys, unresolved, "--target", str(skill(work)))
    assert code == 1 and out["error"]["code"] == "internal"
    assert rows("state, reason") == [("failed", "session_not_started")]
    assert count("SELECT count(*) FROM leases") == 0


def test_an_unresolved_row_that_resolves_to_a_failed_launch_plan_stays_unresolved(
    unresolved: str, step: Step, work: Path, fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.fail("claude-session", "start_dry_run", code=1)
    code, out, _ = resolve(capsys, unresolved, "--target", str(skill(work)))
    assert code == 12 and rows("state") == [("unresolved",)] and slots() == 0


# --- dry run -----------------------------------------------------------------------------------


def test_dry_run_prints_the_propose_dry_run_object_and_writes_nothing(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    before = state_files()
    code, out, _ = resolve(capsys, unresolved, "--target", str(path), "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert out["candidates"] == [
        {"candidate_id": "c1", "target_path": str(path), "tier": "ordinary", "action": "draft"}
    ]
    assert out["launch"]["skill"] == "self-improve:improve"
    valid(out)
    assert state_files() == before and rows("state") == [("unresolved",)] and step.seen == []


def test_dry_run_of_an_existing_key_and_of_a_refused_target(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    with_existing(capsys, path, unresolved)
    before = rows("id, state")
    code, out, _ = resolve(capsys, unresolved, "--target", str(path), "--dry-run")
    assert code == 0 and out["candidates"][0]["action"] == "existing"
    secret = work / "leaky.md"
    secret.write_text(SECRET)
    code, out, _ = resolve(capsys, unresolved, "--target", str(secret), "--dry-run")
    assert code == 0 and out["candidates"][0]["action"] == "refused"
    assert rows("id, state") == before


def test_dry_run_of_a_non_unresolved_proposal_is_not_ready(
    unresolved: str, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    existing = with_existing(capsys, path, unresolved)
    code, out, _ = resolve(capsys, existing, "--target", str(path), "--dry-run")
    assert code == 20 and out["error"]["details"]["reason"] == "not_ready"


def test_dry_run_without_a_store_is_not_found(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert resolve(capsys, "sp-aaaaaaaa", "--target", str(skill(work)), "--dry-run")[0] == 10


# --- races -------------------------------------------------------------------------------------


def test_two_resolves_of_the_same_row_draft_it_once(
    unresolved: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = skill(work)
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)  # stays drafting
    gate = threading.Barrier(2, timeout=30)
    real = proposals.resolve_existing

    def lockstep(*a: Any, **k: Any) -> Any:
        found = real(*a, **k)
        gate.wait()
        return found

    monkeypatch.setattr(proposals, "resolve_existing", lockstep)
    codes: list[int] = [-1, -1]

    def call(i: int) -> None:
        codes[i] = main(["resolve", unresolved, "--target", str(path), "--json"])

    threads = [threading.Thread(target=call, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert sorted(codes) == [0, 20]
    assert rows("state") == [("drafting",)] and slots() == 1


def test_two_resolves_with_different_targets_draft_it_once(
    unresolved: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = skill(work, "a"), skill(work, "b")
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)
    gate = threading.Barrier(2, timeout=30)
    real = proposals.resolve_existing

    def lockstep(*args: Any, **k: Any) -> Any:
        found = real(*args, **k)
        gate.wait()
        return found

    monkeypatch.setattr(proposals, "resolve_existing", lockstep)
    codes: list[int] = [-1, -1]

    def call(i: int, path: Path) -> None:
        codes[i] = main(["resolve", unresolved, "--target", str(path), "--json"])

    threads = [threading.Thread(target=call, args=(i, p)) for i, p in enumerate((a, b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert sorted(codes) == [0, 20]
    assert rows("state") == [("drafting",)] and slots() == 1
