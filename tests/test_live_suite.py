"""``live``: the rest of the live suite (issue #42). BILLED. Never in CI.

Runs after ``tests/test_live_draft.py`` in ``make live`` and shares its ``World`` (one private
root, one ledger and cost cap, one report, one cleanup). Four more billed sessions: a draft that
ends ``ready`` (the edit base), its headless ``edit`` (a real ``claude-session resume`` with
``--input-file`` and ``--skill``: #32 acceptance criterion 5), a draft on a very large skill and a
draft on a heavily nested config. One zero-billed case reads ``resume --dry-run`` on the edit
base's real ``done`` session (the ``origins`` keys).

Same gate and rails as the #30 module (``SELF_IMPROVE_LIVE_DRAFT=1``, a login variable, no CI, the
cap, a haiku model); see ``docs/live-suite.md``. The logic that needs no model is in
``tests/livedraft.py`` and is checked with fakes by ``tests/test_live_suite_rails.py``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from self_improve import config, draft, revise
from self_improve.errors import CliError

from . import livedraft as ld
from . import liveworld as lw

pytestmark = pytest.mark.live


@pytest.fixture(autouse=True)
def isolated_environment(world: lw.World) -> Path:
    """Replaces conftest's per-test home: every test of the live modules shares the world's home."""
    return world.home


@pytest.fixture(autouse=True)
def refuse_real_exec() -> None:
    """Replaces conftest's exec guard: the real siblings run here; ``Allowlist`` guards instead."""


def _case_id(world: lw.World, case: str) -> str:
    first = world.report.observed.get("round_trip_candidate", "c1")
    return ld.case_candidate_ids(str(first))[case]


def _make_target(world: lw.World, *parts: str, text: str) -> Path:
    path = world.root.joinpath("suite", *parts)
    ld.write_private(path, text, world.root)
    return path


# --- the edit base: a ready proposal on its own throwaway skill ---------------------------------


def _edit_base(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Draft once (one billed session) a proposal that must end ``ready``; the origins case and
    the edit case use it. A failure is remembered: nothing is billed twice."""

    def build() -> dict[str, Any]:
        retro_id = world.make_retro()
        cid = _case_id(world, "edit")
        candidate, finding = ld.killable_candidate(cid)
        lw.substitute(monkeypatch, finding, candidate)
        target = _make_target(
            world, "edit", "skills", "release-notes", "SKILL.md", text=ld.TARGET_TEXT
        )
        world.allow_one_draft("edit base draft")
        code, doc, proposal = lw.billed_cli(
            world, capsys, "edit base draft", *ld.propose_argv(retro_id, cid, target)
        )
        facts = {"state": proposal["state"], "reason": proposal.get("reason"), "exit": code}
        assert code == 0 and proposal["state"] == "ready" and proposal.get("outcome") == "edit", (
            f"the edit base is not ready ({facts}); rerun, the model's draft varies"
        )
        return {"proposal": proposal, "target": target}

    return world.edit_base.get(build)  # type: ignore[no-any-return]


def test_the_resume_dry_run_origins_on_a_real_done_session(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _edit_base(world, capsys, monkeypatch)
    proposal = base["proposal"]
    lw.record_plans(world, monkeypatch)
    cfg = config.load(strict=True)
    launch, gate = revise.launch_for(cfg, draft.check_skill_flag(None, cfg))
    del launch
    status = revise.stored_session(proposal["id"], proposal["csession_id"])
    first = len(world.plans)
    started = time.monotonic()
    refusal: str | None = None
    try:
        gate.resume_plan(proposal["csession_id"], status.csession_dir, int(proposal["runs"]) + 1)
    except CliError as exc:
        refusal = f"{exc.condition.name if hasattr(exc.condition, 'name') else exc}: {exc.details}"
    elapsed = round(time.monotonic() - started, 2)
    plans = world.plans[first:]
    origins = plans[-1]["origins"] if plans else {}
    problems = ld.resume_origin_problems(origins, draft.RESUME_CARRIED_KEYS)
    if not plans:
        problems.append("no resume plan was recorded")
    if refusal:
        problems.append(f"the plan check refused the real resume plan: {refusal}")
    ok = not problems
    world.report.record(
        "resume_origins",
        "pass" if ok else "FAIL",
        origins=origins,
        previous_run_keys=ld.previous_run_keys(origins),
        carried=list(draft.RESUME_CARRIED_KEYS),
        cwd=plans[-1]["cwd"] if plans else None,
        elapsed_s=elapsed,
        problems=problems,
    )
    assert ok, problems


def test_a_headless_edit_resumes_the_stored_session_and_keeps_the_artifact_contract(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _edit_base(world, capsys, monkeypatch)
    before, target = base["proposal"], base["target"]
    area = world.root / "suite" / "edit"
    tree = ld.tree_digest(area)
    instruction = world.root / "suite" / "edit-instruction.txt"
    ld.write_private(instruction, ld.EDIT_INSTRUCTION, world.root)
    lw.record_plans(world, monkeypatch)
    first = len(world.plans)
    world.allow_one_draft("edit run")  # the cost cap, then the manual slot an edit reserves
    started = time.monotonic()
    try:  # charged in a finally inside billed_cli, before any check of the result
        code, doc, after = lw.billed_cli(
            world, capsys, "edit run", "edit", before["id"], "--prompt-file", str(instruction)
        )
    except AssertionError as exc:
        elapsed = round(time.monotonic() - started, 1)
        world.report.record("edit", "FAIL", elapsed_s=elapsed, problem=str(exc)[:400])
        pytest.fail(f"edit gave no proposal document: {str(exc)[:400]}")
    elapsed = round(time.monotonic() - started, 1)
    plans = world.plans[first:]
    resume_issues = (
        ld.resume_origin_problems(plans[-1]["origins"], draft.RESUME_CARRIED_KEYS) if plans else []
    )
    if not plans:
        resume_issues.append("no resume plan was recorded")
    problems = ld.edit_problems(before, after, code, resume_issues)
    if after.get("replacements") and after.get("post_sha256"):
        replayed = lw.sha(lw.apply_once(target.read_text(), after["replacements"]))
        if replayed != after["post_sha256"]:
            problems.append("the stored edit does not replay to post_sha256")
    problems += [f"propose/edit wrote: {m}" for m in ld.changed(tree, ld.tree_digest(area))]
    code2, _ = lw.cli(capsys, "reject", after["id"])
    gone_code, _ = (
        lw.status_doc(world, after["csession_id"]) if after.get("csession_id") else (None, None)
    )
    if code2 != 0 or gone_code != 10:
        problems.append(
            f"reject exit {code2}, session status after reject {gone_code} (want 0, 10)"
        )
    facts = {
        "problems": problems,
        "state": after.get("state"),
        "runs": after.get("runs"),
        "revision": after.get("revision"),
        "cost_usd": after.get("cost_usd"),
        "num_turns": after.get("num_turns"),
        "elapsed_s": elapsed,
        "resume_plan": plans[-1] if plans else None,
        "status_run": lw.status_run(world, before["csession_id"]) if gone_code != 10 else {},
    }
    world.report.record("edit", "pass" if not problems else "FAIL", **facts)
    assert problems == [], problems


# --- the probes: a very large skill and a heavily nested config ----------------------------------


def _probe(
    world: lw.World,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    key: str,
    case: str,
    target: Path,
    built: tuple[dict[str, Any], dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    retro_id = world.make_retro()
    candidate, finding = built
    lw.substitute(monkeypatch, finding, candidate)
    world.allow_one_draft(f"{key} draft")
    area = ld.probe_area(target, world.root / "suite")
    tree = ld.tree_digest(area)
    code, doc, proposal = lw.billed_cli(
        world, capsys, f"{key} draft", *ld.propose_argv(retro_id, candidate["id"], target)
    )
    ok, why = ld.probe_verdict(proposal["state"], proposal.get("reason"))
    problems = [] if ok else [why]
    problems += [f"files changed: {m}" for m in ld.changed(tree, ld.tree_digest(area))]
    if proposal["state"] == "ready":
        post = lw.apply_once(target.read_text(), proposal["replacements"])
        if lw.sha(post) != proposal["post_sha256"]:
            problems.append("the stored edit does not replay to post_sha256")
        if key == "nested":
            try:
                depth = ld.json_depth(json.loads(post))
            except ValueError:
                depth = -1
            if depth != ld.NESTED_DEPTH:
                problems.append(f"the edited config has depth {depth}, not {ld.NESTED_DEPTH}")
        lw.cli(capsys, "reject", proposal["id"])
    facts = {
        "case": case,
        "candidate": candidate["id"],
        "state": proposal["state"],
        "reason": proposal.get("reason"),
        "outcome": proposal.get("outcome"),
        "exit": code,
        "target_bytes": len(target.read_bytes()),
        "cost_usd": proposal.get("cost_usd"),
        "num_turns": proposal.get("num_turns"),
        "problems": problems,
    }
    world.report.record(key, "pass" if not problems else "FAIL", **facts)
    return proposal, problems


def test_a_very_large_skill_is_drafted_or_declined_without_touching_anything(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = _case_id(world, "large")
    text = ld.large_skill_text()
    assert ld.LARGE_SKILL_BYTES - 128 <= len(text.encode()) <= ld.LARGE_SKILL_BYTES
    target = _make_target(world, *ld.LARGE_TARGET_PARTS, text=text)
    _, problems = _probe(
        world, capsys, monkeypatch, key="large", case="large", target=target,
        built=ld.large_candidate(cid),
    )  # fmt: skip
    assert problems == [], problems


def test_a_heavily_nested_config_is_drafted_or_declined_without_touching_anything(
    world: lw.World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = _case_id(world, "nested")
    text = ld.nested_config_text()
    assert ld.json_depth(json.loads(text)) == ld.NESTED_DEPTH
    target = _make_target(world, *ld.NESTED_TARGET_PARTS, text=text)
    _, problems = _probe(
        world, capsys, monkeypatch, key="nested", case="nested", target=target,
        built=ld.nested_candidate(cid),
    )  # fmt: skip
    assert problems == [], problems
