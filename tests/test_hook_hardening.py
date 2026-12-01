# ruff: noqa: F811, F401
"""Hardening of the hook payloads and call sites (issue #40, review round 1).

The one validator of row-derived payload fields (``hooks.row_ids``) and its fail-closed rule, the
signal and lease edge cases of the ``post-attention`` call sites, the scan lease while a
``post-attention`` hook runs, and the schema's proposal-id constraint.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from self_improve import accepthooks, apply, applyflow, hooks, leases, session, sigexit, store
from self_improve.commands import cmd_propose
from self_improve.errors import CliError

from . import schemacheck
from .test_accept import PID, SNAPSHOT, ready  # noqa: F401
from .test_accept_hooks import (  # noqa: F401  (fixtures and helpers)
    config,
    fixed_event_id,
    lines,
    row,
    run_accept,
)
from .test_apply import (  # noqa: F401  (fixtures)
    clock,
    db,
    no_tty,
    state_dir,
    target,
)
from .test_hook_payloads import (  # noqa: F401  (fixtures and helpers)
    LABELS,
    MARKER,
    hook_config,
    propose,
)
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    Step,
    candidate,
    fake,
    modes,
    rows,
    set_candidates,
    skill,
    work,
    write_config,
)

pytestmark = pytest.mark.usefixtures("fake_shell")

SPEC = [{"cmd": "x", "timeout": 1.0}]


def stub_row(**over: Any) -> Any:
    data: dict[str, Any] = {
        "labels": json.dumps(LABELS),
        "retro_id": RETRO,
        "candidate_id": "c1",
        "reason": "write_failed",
    }
    pid = over.pop("id", "sp-aaaaaaaa")
    state = over.pop("state", "failed")
    data.update(over)
    return SimpleNamespace(id=pid, state=state, data=data)


CORRUPT: list[tuple[str, dict[str, Any]]] = [
    ("labels_object", {"labels": json.dumps({"a": "b"})}),
    ("labels_free_string", {"labels": f"free text {MARKER}"}),
    ("labels_json_string", {"labels": json.dumps("a=b")}),
    ("labels_nested", {"labels": json.dumps([["a=b"]])}),
    ("labels_free_text", {"labels": json.dumps([f"Hello {MARKER}"])}),
    ("labels_not_str", {"labels": json.dumps([1])}),
    ("labels_too_many", {"labels": json.dumps([f"k{i}=v" for i in range(65)])}),
    ("labels_duplicate", {"labels": json.dumps(["a=b", "a=b"])}),
    ("labels_none", {"labels": None}),
    ("retro_hostile", {"retro_id": f"ra-aaaaaaaa; {MARKER}"}),
    ("retro_none", {"retro_id": None}),
    ("candidate_hostile", {"candidate_id": "c99"}),
    ("id_hostile", {"id": f"sp-../{MARKER}"}),
]


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every hook the runner is asked to start."""
    calls: list[Any] = []
    monkeypatch.setattr(hooks, "_run_one", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(hooks, "configured", lambda cfg, name: list(SPEC))
    return calls


def test_a_valid_row_passes_the_validator_and_fires(ran: list[Any]) -> None:
    hooks.fire_post_attention(object(), stub_row(), "draft_failed")  # type: ignore[arg-type]
    assert len(ran) == 1


def test_an_error_while_firing_post_attention_never_escapes(
    ran: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("runner")

    monkeypatch.setattr(hooks, "run_post", broken)
    hooks.fire_post_attention(object(), stub_row(), "draft_failed")  # type: ignore[arg-type]


@pytest.mark.parametrize(("case", "over"), CORRUPT, ids=[c[0] for c in CORRUPT])
def test_a_corrupt_row_fires_no_post_attention_and_warns(
    case: str, over: dict[str, Any], ran: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    hooks.fire_post_attention(object(), stub_row(**over), "draft_failed")  # type: ignore[arg-type]
    err = capsys.readouterr().err
    assert ran == [] and "hook_payload_invalid" in err and MARKER not in err


@pytest.mark.parametrize(("case", "over"), CORRUPT, ids=[c[0] for c in CORRUPT])
def test_a_corrupt_row_vetoes_pre_draft_without_running_a_hook(
    case: str, over: dict[str, Any], ran: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    result = hooks.run_pre_draft(
        object(),  # type: ignore[arg-type]
        stub_row(state="drafting", **over),
        candidate={"target_class": "skill", "risk": "medium"},
        tier="ordinary",
        model=None,
        revision=1,
    )
    err = capsys.readouterr().err
    assert result.verdict == "veto" and ran == []
    assert "hook_payload_invalid" in err and MARKER not in err


def confirmed(proposal: Any) -> Any:
    derived = SimpleNamespace(
        proposal=proposal,
        action="accept",
        plan=SimpleNamespace(path="/x/SKILL.md"),
        tier="ordinary",
        plan_sha256="a" * 64,
        identity=SimpleNamespace(sha256="b" * 64),
    )
    return SimpleNamespace(cfg=object(), derived=derived)


@pytest.mark.parametrize(("case", "over"), CORRUPT, ids=[c[0] for c in CORRUPT])
def test_a_corrupt_row_vetoes_pre_accept_and_fires_no_post_accept(
    case: str, over: dict[str, Any], ran: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    c = confirmed(stub_row(state="ready", **over))
    with pytest.raises(CliError) as caught:
        accepthooks.run_pre_accept(c, lambda: None)
    assert caught.value.exit_code == 11
    accepthooks.run_post_accept(c, "applied", "c" * 64)
    err = capsys.readouterr().err
    assert ran == [] and "hook_payload_invalid" in err and MARKER not in err


def test_a_valid_row_reaches_pre_accept_and_post_accept(
    ran: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    c = confirmed(stub_row(state="ready"))
    asked: list[str] = []

    def fake_pre(*_a: Any, **k: Any) -> Any:
        asked.append(k["name"])
        return hooks.HookResult("continue")

    monkeypatch.setattr(hooks, "run_pre", fake_pre)
    accepthooks.run_pre_accept(c, lambda: None)
    accepthooks.run_post_accept(c, "applied", "c" * 64)
    assert asked == ["pre-accept"] and len(ran) == 1


@pytest.mark.parametrize(
    ("name", "object_id", "object_type"),
    [
        ("post-attention", "sp-../x", "proposal"),
        ("post-attention", f"sp-aaaaaaaa {MARKER}", "proposal"),
        ("post-attention", "sr-ABC", "scan"),
        ("post-attention", "sp-aaaaaaaa", "other"),
        ("bogus", "sp-aaaaaaaa", "proposal"),
    ],
)
def test_the_hook_environment_refuses_ids_outside_their_grammar(
    name: str, object_id: str, object_type: str, ran: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(hooks.PayloadInvalid):
        hooks.hook_env(name, object_id, object_type)
    hooks.run_post(SPEC, name=name, object_id=object_id, object_type=object_type, payload={})
    assert (
        hooks.run_pre(
            SPEC, name=name, object_id=object_id, object_type=object_type, payload={}
        ).verdict
        == "veto"
    )
    assert ran == [] and "hook_payload_invalid" in capsys.readouterr().err


def test_the_hook_environment_accepts_a_proposal_and_a_scan_id() -> None:
    assert hooks.hook_env("post-attention", "sp-aaaaaaaa", "proposal")["SELF_IMPROVE_ID"]
    assert hooks.hook_env("post-attention", "sr-abcdefgh", "scan")["SELF_IMPROVE_ID"]


# --- R17: the schema pins a proposal reason's object_id ----------------------------------------


def attention_payload(**over: Any) -> dict[str, Any]:
    payload = hooks.post_attention_payload(
        proposal_id="sp-aaaaaaaa",
        labels=LABELS,
        reason="proposal_ready",
        retro_id=RETRO,
        candidate_id="c1",
        failure_reason=None,
    )
    return payload | over


@pytest.mark.parametrize("object_id", ["sr-abcdefgh", "anything", "sp-AAAAAAAA", "sp-aaaa"])
def test_a_proposal_reason_needs_a_proposal_id_as_object_id(object_id: str) -> None:
    assert schemacheck.errors(attention_payload(), "hooks/post-attention.json") == []
    bad = attention_payload(object_id=object_id)
    assert schemacheck.errors(bad, "hooks/post-attention.json") != []


# --- R2 / R13: applyflow's first attempt and deferred branch -------------------------------------


def invalid_edit() -> applyflow.StepFailure:
    return applyflow.StepFailure(
        CliError("failed.invalid_edit", rule="post_mismatch"), "accept_failed", "invalid_edit"
    )


def lease_count(db: store.Store) -> int:
    return db.conn.execute("SELECT count(*) FROM leases").fetchone()[0]


def second_derive_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    real = applyflow.derive
    calls: list[int] = []

    def derive(*a: Any, **k: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise invalid_edit()
        return real(*a, **k)

    monkeypatch.setattr(applyflow, "derive", derive)


def test_a_failing_second_derivation_fires_attention_once_after_the_lease_release(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_attention=[f"stdin {tmp_path}/in; count {tmp_path}/n"])
    second_derive_fails(monkeypatch)
    held: list[int] = []
    real = hooks._run_one

    def spy(*a: Any, **k: Any) -> Any:
        held.append(lease_count(db))
        return real(*a, **k)

    monkeypatch.setattr(hooks, "_run_one", spy)
    code, _, err = run_accept(capsys, target)
    assert code == 12, err
    assert row(db)["state"] == "failed" and len(lines(tmp_path / "n")) == 1
    assert held == [0]  # fired once, with no lease held
    payload = json.loads((tmp_path / "in").read_text())
    assert payload["details"]["failure_reason"] == "invalid_edit"


@pytest.mark.parametrize("where", ["first", "deferred"])
def test_a_signal_in_the_attention_hook_of_a_failed_check_keeps_the_stored_exit_code(
    where: str,
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if where == "first":
        ready(db, target, replacements=json.dumps([{"old": "not there", "new": "x"}]))
    else:
        ready(db, target)
        second_derive_fails(monkeypatch)
    config(post_attention=["exit 0"])
    calls: list[int] = []

    def signalled(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        raise sigexit.SignalExit(130)

    monkeypatch.setattr(hooks, "_run_one", signalled)
    code, _, err = run_accept(capsys, target)
    assert code == 12, err  # the stored CliError, not the signal's 130
    assert row(db)["state"] == "failed" and calls == [1]


# --- R5: a post-accept error does not skip the attention hook --------------------------------


def write_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apply, "store_pre_image", lambda *_a: (_ for _ in ()).throw(OSError("x")))


def test_a_post_accept_payload_error_does_not_skip_post_attention_of_a_failed_write(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_accept=["exit 0"], post_attention=[f"count {tmp_path}/n"])
    write_fails(monkeypatch)

    def broken(**_k: Any) -> Any:
        raise RuntimeError("payload")

    monkeypatch.setattr(accepthooks, "post_accept_payload", broken)
    assert run_accept(capsys, target)[0] == 12
    assert len(lines(tmp_path / "n")) == 1


def test_a_signal_in_the_post_accept_hook_loses_the_attention_hook_and_keeps_the_exit_code(
    capsys: pytest.CaptureFixture[str],
    db: store.Store,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(db, target)
    config(post_accept=["exit 0"], post_attention=[f"count {tmp_path}/n"])
    write_fails(monkeypatch)
    real = hooks._run_one

    def runner(*a: Any, **k: Any) -> Any:
        if k["name"] == "post-accept":
            raise sigexit.SignalExit(130)
        return real(*a, **k)

    monkeypatch.setattr(hooks, "_run_one", runner)
    assert run_accept(capsys, target)[0] == 12
    assert lines(tmp_path / "n") == []  # documented: never retried


# --- R12: no text of the row reaches the stdin of the accept hooks -----------------------------


def test_no_text_of_the_row_reaches_the_accept_hooks(
    capsys: pytest.CaptureFixture[str], db: store.Store, target: Path, tmp_path: Path
) -> None:
    snapshot = SNAPSHOT | {"proposal": MARKER, "target_hint": MARKER}
    ready(db, target, rationale=MARKER, candidate=json.dumps(snapshot))
    config(
        pre_accept=[f"stdin {tmp_path}/pre"],
        post_accept=[f"stdin {tmp_path}/post"],
    )
    assert run_accept(capsys, target)[0] == 0
    for name in ("pre", "post"):
        text = (tmp_path / name).read_text()
        assert text and MARKER not in text and "Run tests first." not in text


# --- propose: R3, R6, R16 ---------------------------------------------------------------------


def test_a_signal_in_the_attention_hook_keeps_the_stored_propose_result(
    fake: Any,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hook_config("exit 0")

    def signalled(*_a: Any, **_k: Any) -> Any:
        raise sigexit.SignalExit(130)

    monkeypatch.setattr(hooks, "_run_one", signalled)
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    code, doc = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    assert rows("state") == [("ready",)]


def test_a_lost_lease_before_the_run_neither_logs_nor_fires_for_a_row_settled_elsewhere(
    fake: Any,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    count = tmp_path / "count"
    hook_config(f"count {count}")
    logged: list[str] = []
    monkeypatch.setattr(cmd_propose, "_log", lambda hand, r, *a: logged.append(r.state))

    def lose(hand: Any, r: Any, lease: Any, prepared: Any) -> Any:
        with hand.db.write() as tx:  # another process settled the row meanwhile
            tx.execute(
                "UPDATE proposals SET state = 'failed', reason = 'runner_lost' WHERE id = ?",
                (r.id,),
            )
        raise session.LeaseLost

    monkeypatch.setattr(cmd_propose, "_pre_draft", lose)
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    code, _ = propose(capsys, work)
    assert code == 20
    assert not count.exists()  # no attention for a row another holder settled
    assert logged == ["drafting"]  # only the start record, no second one


def test_an_interrupted_draft_enters_failed_and_fires_no_post_attention(
    fake: Any,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    count = tmp_path / "count"
    hook_config(f"count {count}")

    def interrupted(_prepared: Any) -> None:
        raise sigexit.SignalExit(130)

    monkeypatch.setattr(cmd_propose, "model_step", interrupted)
    code, _ = propose(capsys, work)
    assert code == 130
    assert rows("state, reason") == [("failed", "interrupted")]
    assert not count.exists()
