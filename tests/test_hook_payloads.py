# ruff: noqa: F811, F401
"""The ``post-attention`` hook and the payload contract of every hook (issue #40).

Goldens, the schemas, the pinned notice-route input rules, a text-leak check with hostile row
contents, the drop-in order, ``async`` post hooks and the state changes that do (and do not) fire
attention. Hooks run through ``tests/fakebin/sh`` (``fake_shell``).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from self_improve import gateway, hooks, proposals, store
from self_improve.commands import cmd_propose

from . import execguard, noticeroute_rules, schemacheck
from . import livedraft as ld
from . import liveworld as lw
from .conftest import REAL_ENVIRON
from .fakes import FakeScript
from .golden import Golden
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    Step,
    candidate,
    cli,
    fake,
    modes,
    rows,
    set_candidates,
    skill,
    step,
    work,
    write_config,
)

pytestmark = pytest.mark.usefixtures("fake_shell")

EVENT = "ev-" + "a" * 26
LABELS = [f"retro={RETRO}", "candidate=c1"]
SCAN_ID = "sr-abcdefgh"


@pytest.fixture(autouse=True)
def fixed_event_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "new_event_id", lambda: EVENT)


def attention(reason: str, failure: str | None = None) -> dict[str, Any]:
    return hooks.post_attention_payload(
        proposal_id="sp-aaaaaaaa",
        labels=LABELS,
        reason=reason,
        retro_id=RETRO,
        candidate_id="c1",
        failure_reason=failure,
    )


def scan_failing() -> dict[str, Any]:
    return hooks.scan_failing_payload(
        scan_id=SCAN_ID,
        consecutive_failures=3,
        first_failed_at="2026-11-30T10:00:00Z",
        last_failed_at="2026-11-30T12:00:00Z",
    )


CASES = [
    ("hook_post_attention_ready.json", lambda: attention("proposal_ready")),
    ("hook_post_attention_failed.json", lambda: attention("draft_failed", "hook_vetoed")),
    ("hook_post_attention_write_failed.json", lambda: attention("draft_failed", "write_failed")),
    ("hook_post_attention_scan_failing.json", scan_failing),
]


@pytest.mark.parametrize(("name", "make"), CASES, ids=[c[0] for c in CASES])
def test_golden_payload_per_reason_validates_against_the_schema(
    golden: Golden, name: str, make: Any
) -> None:
    payload = make()
    assert schemacheck.errors(payload, "hooks/post-attention.json") == []
    golden.check_json(name, payload)


def test_golden_pre_draft_payload_validates_against_the_schema(golden: Golden) -> None:
    payload = hooks.pre_draft_payload(
        proposal_id="sp-aaaaaaaa",
        labels=LABELS,
        retro_id=RETRO,
        candidate_id="c1",
        revision=1,
        target_class="skill",
        risk="medium",
        tier="ordinary",
        model=None,
    )
    assert schemacheck.errors(payload, "hooks/pre-draft.json") == []
    golden.check_json("hook_pre_draft.json", payload)


@pytest.mark.parametrize(("name", "make"), CASES, ids=[c[0] for c in CASES])
def test_the_pinned_notice_route_rules_accept_every_post_attention_payload(
    name: str, make: Any
) -> None:
    seen = noticeroute_rules.check(json.dumps(make(), ensure_ascii=True, sort_keys=True))
    assert seen["source"] == "self-improve" and seen["hook"] == "post-attention"
    assert seen["labels_ignored"] == 0
    assert seen["event_id_plain"] and seen["object_id_plain"]


def test_the_pinned_rules_reject_what_the_router_rejects() -> None:
    good = json.dumps(attention("proposal_ready"))
    noticeroute_rules.check(good)
    for bad in (
        "[]",
        '{"tool": "self-improve", "tool": "x", "hook": "h"}',
        '{"tool": "self-improve", "hook": "Bad Hook"}',
        '{"tool": "self-improve", "hook": "h", "n": NaN}',
        '{"tool": "self-improve"}',
    ):
        with pytest.raises(noticeroute_rules.Rejected):
            noticeroute_rules.check(bad)
    ignored = json.loads(good) | {"labels": ["Bad Label", "k=v"]}
    assert noticeroute_rules.check(json.dumps(ignored))["labels_ignored"] == 1


def test_the_pinned_rules_count_absent_labels_as_none_ignored_and_a_non_list_as_one() -> None:
    base = {"tool": "self-improve", "hook": "post-attention"}
    assert noticeroute_rules.check(json.dumps(base))["labels_ignored"] == 0
    assert noticeroute_rules.check(json.dumps(base | {"labels": "x=y"}))["labels_ignored"] == 1
    assert noticeroute_rules.check(json.dumps(base | {"labels": None}))["labels_ignored"] == 1


@pytest.mark.parametrize("number", ["1e999", "-1e999"])
def test_the_pinned_rules_reject_a_float_overflow(number: str) -> None:
    text = '{"tool": "self-improve", "hook": "post-attention", "n": ' + number + "}"
    with pytest.raises(noticeroute_rules.Rejected):
        noticeroute_rules.check(text)


def test_scan_failing_timestamps_are_text_for_where_only() -> None:
    """The timestamps contain ``:``, so they are not notice-route "plain" strings: a rule may
    compare them in ``where`` but a template never renders them."""
    details = scan_failing()["details"]
    for key in ("first_failed_at", "last_failed_at"):
        assert isinstance(details[key], str)
        assert not noticeroute_rules.PLAIN_RE.fullmatch(details[key])
    assert schemacheck.errors(scan_failing(), "hooks/post-attention.json") == []


def test_a_payload_that_breaks_the_schema_is_caught() -> None:
    bad = attention("proposal_ready") | {"retro": "free text"}
    assert schemacheck.errors(bad, "hooks/post-attention.json") != []
    mismatched = attention("proposal_ready", "hook_vetoed")
    assert schemacheck.errors(mismatched, "hooks/post-attention.json") != []


# --- the live flow --------------------------------------------------------------------------


def hook_config(*cmds: str, name: str = "post-attention", extra: str = "") -> None:
    items = "".join(f"    - cmd: {json.dumps(c)}\n{extra}" for c in cmds)
    write_config(Path(os.environ["HOME"]), f"hooks:\n  {name}:\n{items}")


def propose(
    capsys: pytest.CaptureFixture[str], work: Path, text: str = "# Demo\nBody.\n"
) -> tuple[int, Any]:
    path = skill(work, text=text)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    return code, doc


def test_a_draft_that_becomes_ready_fires_once_with_the_ready_payload(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    golden: Golden,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen, count = tmp_path / "in.json", tmp_path / "count"
    hook_config(f"stdin {seen}; count {count}")
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    code, doc = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    assert len(count.read_text().splitlines()) == 1
    payload = json.loads(seen.read_text())
    assert schemacheck.errors(payload, "hooks/post-attention.json") == []
    assert payload["reason"] == "proposal_ready" and payload["object_type"] == "proposal"
    assert payload["object_id"] == doc["proposals"][0]["id"]
    assert payload["details"] == {"retro_id": RETRO, "candidate_id": "c1", "failure_reason": None}
    noticeroute_rules.check(seen.read_text())


def test_a_vetoed_draft_fires_draft_failed_with_the_closed_reason(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    step: Step,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen = tmp_path / "in.json"
    write_config(
        Path(os.environ["HOME"]),
        "hooks:\n  pre-draft:\n    - cmd: 'exit 1'\n  post-attention:\n"
        f"    - cmd: {json.dumps(f'stdin {seen}')}\n",
    )
    code, doc = propose(capsys, work)
    assert code == 11 and doc["proposals"][0]["state"] == "failed"
    payload = json.loads(seen.read_text())
    assert schemacheck.errors(payload, "hooks/post-attention.json") == []
    assert payload["reason"] == "draft_failed"
    assert payload["details"]["failure_reason"] == "hook_vetoed"


def test_a_draft_that_stays_no_change_fires_nothing(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    step: Step,
    capsys: pytest.CaptureFixture[str],
) -> None:
    count = tmp_path / "count"
    hook_config(f"count {count}")
    code, doc = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "no_change"
    assert not count.exists()


@pytest.mark.parametrize("cmd", ["exit 1", "exit 13", "kill KILL", "exit 127", "sleep 30"])
def test_a_failing_post_attention_hook_changes_no_outcome(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmd: str,
) -> None:
    write_config(
        Path(os.environ["HOME"]),
        f"hooks:\n  post-attention:\n    - cmd: {json.dumps(cmd)}\n      timeout: 0.5\n",
    )
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    code, doc = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    assert rows("state") == [("ready",)]


def test_a_payload_that_cannot_be_built_changes_no_outcome(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hook_config("exit 0")

    def boom(**_k: Any) -> Any:
        raise RuntimeError("payload")

    monkeypatch.setattr(hooks, "post_attention_payload", boom)
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    code, doc = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"


MARKER = "LEAKMARKER-9f3a"


def test_no_text_of_the_row_reaches_any_payload(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The candidate (its proposal text and hint), the stored rationale and the target's own text
    carry a marker; the stdin of ``pre-draft`` and ``post-attention`` carries none of it."""
    pre, post = tmp_path / "pre.json", tmp_path / "post.json"
    write_config(
        Path(os.environ["HOME"]),
        f"hooks:\n  pre-draft:\n    - cmd: {json.dumps(f'stdin {pre}')}\n"
        f"  post-attention:\n    - cmd: {json.dumps(f'stdin {post}')}\n",
    )
    set_candidates(fake, candidate("c1") | {"proposal": MARKER, "target_hint": MARKER})
    inner = Step(ready=("c1",))

    def marked(prepared: Any) -> None:
        inner(prepared)
        with prepared.db.write() as tx:
            tx.execute("UPDATE proposals SET rationale = ?", (MARKER,))

    monkeypatch.setattr(cmd_propose, "model_step", marked)
    code, doc = propose(capsys, work, text=f"# Demo\nBody.\n{MARKER}\n")
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    for seen in (pre, post):
        text = seen.read_text()
        assert text
        for forbidden in (MARKER, "Better body.", "The body can say more.", "Body.", "skills/demo"):
            assert forbidden not in text


def test_the_dropin_hooks_append_to_the_user_list_and_both_run_in_order(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    order = tmp_path / "order"
    home = Path(os.environ["HOME"])
    write_config(
        home,
        f"hooks:\n  post-attention:\n    - cmd: {json.dumps(f'count {order}')}\n",
    )
    dropins = home / ".config" / "self-improve" / "config.d"
    dropins.mkdir(mode=0o700)
    (dropins / "10.yaml").write_text(
        f"hooks:\n  post-attention:\n    - cmd: {json.dumps(f'out second; count {order}')}\n"
    )
    (dropins / "10.yaml").chmod(0o600)
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    calls: list[str] = []
    real = hooks._run_one

    def spy(spec: Any, **k: Any) -> Any:
        calls.append(spec["cmd"])
        return real(spec, **k)

    monkeypatch.setattr(hooks, "_run_one", spy)
    code, _ = propose(capsys, work)
    assert code == 0
    assert calls == [f"count {order}", f"out second; count {order}"]
    assert len(order.read_text().splitlines()) == 2


def test_async_post_hooks_run_in_order_and_are_finished_before_the_call_returns(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``async`` is accepted on a post hook and, in 0.x, changes nothing: no hook outlives the
    call, none holds a lease and none can change the stored result."""
    first, second = tmp_path / "first", tmp_path / "second"
    write_config(
        Path(os.environ["HOME"]),
        "hooks:\n  post-attention:\n"
        f"    - cmd: {json.dumps(f'sleep 0.3; touch {first}')}\n      async: true\n"
        f"    - cmd: {json.dumps(f'touch {second}')}\n      async: true\n",
    )
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    code, doc = propose(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    assert first.exists() and second.exists()  # both done on return


def test_a_hook_runs_without_a_lease_and_may_call_self_improve(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    held: list[int] = []
    real = hooks._run_one

    def spy(spec: Any, **k: Any) -> Any:
        with store.open_store() as db:
            held.append(db.conn.execute("SELECT count(*) FROM leases").fetchone()[0])
        return real(spec, **k)

    hook_config("exit 0")
    monkeypatch.setattr(hooks, "_run_one", spy)
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    assert propose(capsys, work)[0] == 0
    assert held == [0]


# --- paths that fire no hook ----------------------------------------------------------------


@pytest.mark.parametrize("state", ["unresolved", "no_change", "stale", "rejected", "expired"])
def test_only_ready_and_failed_name_an_attention_reason(state: str) -> None:
    assert cmd_propose.ATTENTION_REASONS.get(state) is None
    assert cmd_propose.ATTENTION_REASONS == {"ready": "proposal_ready", "failed": "draft_failed"}


def test_a_row_in_an_unexpected_state_or_reason_fires_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(hooks, "run_post", lambda *a, **k: ran.append(1))
    cfg = _config_with_hook(monkeypatch)
    row = _fake_row("applied", None)
    hooks.fire_post_attention(cfg, row, "proposal_ready")
    hooks.fire_post_attention(cfg, _fake_row("failed", "bogus reason"), "draft_failed")
    hooks.fire_post_attention(cfg, _fake_row("ready", None), "scan_failing")
    hooks.fire_post_attention(cfg, _fake_row("failed", "write_failed"), "proposal_ready")
    assert ran == []


def _config_with_hook(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(hooks, "configured", lambda cfg, name: [{"cmd": "x", "timeout": 1.0}])
    return object()


def _fake_row(state: str, reason: str | None) -> Any:
    class Row:
        id = "sp-aaaaaaaa"

        def __init__(self) -> None:
            self.state = state
            self.data = {
                "labels": json.dumps(LABELS),
                "retro_id": RETRO,
                "candidate_id": "c1",
                "reason": reason,
            }

    return Row()


# --- the contract of every hook ----------------------------------------------------------------

SHA = "a" * 64


def every_payload() -> list[tuple[str, dict[str, Any]]]:
    from self_improve import accepthooks

    return [
        (
            "pre-draft",
            hooks.pre_draft_payload(
                proposal_id="sp-aaaaaaaa",
                labels=LABELS,
                retro_id=RETRO,
                candidate_id="c1",
                revision=2,
                target_class="skill",
                risk="medium",
                tier="ordinary",
                model=None,
            ),
        ),
        (
            "pre-accept",
            accepthooks.pre_accept_payload(
                proposal_id="sp-aaaaaaaa",
                labels=LABELS,
                action="accept",
                target_path="/x/SKILL.md",
                tier="ordinary",
                plan_sha256=SHA,
            ),
        ),
        (
            "post-accept",
            accepthooks.post_accept_payload(
                proposal_id="sp-aaaaaaaa",
                labels=LABELS,
                action="undo",
                result="stale",
                pre_sha256=SHA,
                post_sha256=None,
                tier="ordinary",
            ),
        ),
        ("post-attention", attention("proposal_ready")),
        ("post-attention", scan_failing()),
    ]


@pytest.mark.parametrize(("hook", "payload"), every_payload(), ids=lambda v: str(v)[:20])
def test_every_payload_meets_the_schema_and_the_pinned_router_rules(
    hook: str, payload: dict[str, Any]
) -> None:
    assert schemacheck.errors(payload, f"hooks/{hook}.json") == []
    seen = noticeroute_rules.check(json.dumps(payload, ensure_ascii=True, sort_keys=True))
    assert (seen["source"], seen["hook"]) == ("self-improve", hook)
    assert seen["labels_ignored"] == 0 and seen["event_id_plain"] and seen["object_id_plain"]
    assert payload["reads_third_party"] is False and payload["tainted"] is False
    assert "repo" not in payload
    assert payload["object_type"] == (
        "scan" if payload["object_id"].startswith("sr-") else "proposal"
    )
    assert (payload["labels"] == []) == (payload["object_type"] == "scan")
    # null fields stay in the payload
    assert {"post-accept": "post_sha256", "pre-draft": "model"}.get(hook, "tool") in payload


def test_a_hostile_proposal_row_puts_no_text_into_any_attention_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose free-text columns are hostile: only ids, labels and closed words are read."""
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(hooks, "run_post", lambda specs, **k: sent.append(k["payload"]))
    monkeypatch.setattr(hooks, "configured", lambda cfg, name: [{"cmd": "x", "timeout": 1.0}])
    row = _fake_row("ready", None)
    for column in ("rationale", "candidate", "replacements", "target_path", "model"):
        row.data[column] = f"{MARKER} $(rm -rf /) ‮ {{{{x}}}}"
    hooks.fire_post_attention(cast(Any, object()), row, "proposal_ready")
    assert len(sent) == 1 and MARKER not in json.dumps(sent[0])
    assert schemacheck.errors(sent[0], "hooks/post-attention.json") == []


@pytest.fixture
def real_notice_route(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """The real ``notice-route`` for the one test that asks for it, ``(binary, PATH)``.

    The autouse ``refuse_real_exec`` allows only the interpreter and the fakes, so this fixture
    lifts it for exactly this binary, and only under the live opt-in (``SELF_IMPROVE_LIVE_DRAFT=1``,
    no CI variable): without the opt-in the test skips before anything is lifted. The lift is
    this test's own ``monkeypatch`` (undone at its teardown), ``gateway.run`` is limited to this one
    program for the same span, and the PATH is the real one captured before ``fake_shell`` replaced
    it. See ``docs/live-suite.md``."""
    try:
        ld.evaluate_unbilled(REAL_ENVIRON)
    except ld.LiveSkipped as exc:
        pytest.skip(str(exc))
    except ld.LiveRefused as exc:
        pytest.fail(f"refused: {exc}", pytrace=False)
    path = REAL_ENVIRON.get("PATH", "")
    found = shutil.which(ld.NOTICE_ROUTE, path=path)
    if found is None:
        pytest.skip("notice-route is not installed")
    real = execguard.allow_extra(monkeypatch, found)
    allow = ld.Allowlist(lw.REAL_RUN, {ld.NOTICE_ROUTE: real}, programs=(ld.NOTICE_ROUTE,))
    monkeypatch.setattr(gateway, "run", allow)
    return real, path


@pytest.mark.live
def test_the_real_notice_route_accepts_every_payload(
    tmp_path: Path, real_notice_route: tuple[str, str]
) -> None:
    """Needs the real ``notice-route`` on PATH and the live opt-in; pipes each payload through
    ``notice-route test --stdin-json --config <tmp>/config.yaml`` and asserts a hook shape with no
    ignored label. The config (``enabled: false``) is passed explicitly: notice-route reads its
    home from the passwd database, so ``HOME`` and ``XDG_*`` isolate nothing. Never part of
    ``make verify``; the exec guard is lifted for this binary alone (``real_notice_route``)."""
    binary, path = real_notice_route
    config = tmp_path / "config.yaml"
    config.write_text("enabled: false\n")
    config.chmod(0o600)
    seen: list[str] = []
    for hook, payload in every_payload():
        # A disabled router would exit 22 (nothing to do: notice-route's EXIT_NOOP) with the
        # document printed; ``--exit-zero-on-noop`` (notice-route v0.33.2,
        # ``test`` and ``send``) maps exactly that 22 to 0, so 0 is the one accepted exit.
        done = gateway.run(
            [
                binary,
                "test",
                "--stdin-json",
                "--json",
                "--exit-zero-on-noop",
                "--config",
                str(config),
            ],
            timeout=30,
            stdin=json.dumps(payload),
            env={"PATH": path},
        )
        assert done.returncode == 0, hook
        doc = json.loads(done.stdout)
        assert doc["source"] == "self-improve" and doc["hook"] == hook
        assert doc["shape"] == "hook" and doc["labels_ignored"] == 0
        seen.append(hook)
    print(ld.fact_line("notice_route", "pass", hooks=seen), file=sys.__stderr__, flush=True)
