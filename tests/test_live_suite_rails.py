"""The rails and helpers of the live suite (issue #42), checked with fakes in the default suite.

Nothing here starts a model, a sibling tool or ``make``: the gate that ``make live`` runs, the
Makefile text, the exec-guard override of the notice-route test, the probe builders and verdicts,
and the checklist are all plain functions and files.
"""

from __future__ import annotations

import errno
import inspect
import io
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from self_improve import draft, edit, gateway, parse, retro, secrets, store

from . import execguard, faketty, homeguard, liverace
from . import livedraft as ld
from . import liveworld as lw
from . import test_live_draft as live_draft
from . import test_live_suite as live_suite
from .test_accept import NOW, PRE
from .test_live_draft_rails import FakeCalls

GOOD = {ld.OPT_IN: "1", "ANTHROPIC_API_KEY": "sk-secret-value"}
FOUND = {name: f"/usr/bin/{name}" for name in (*ld.REQUIRED_BINARIES, *ld.SANDBOX_BINARIES)}
REPO = Path(__file__).resolve().parent.parent
LIVE_MODULES = (
    "tests/test_live_draft.py",
    "tests/test_live_suite.py",
    "tests/test_live_race.py",
    "tests/test_hook_payloads.py",
)


def which(name: str) -> str | None:
    return FOUND.get(name)


# --- the gate that `make live` runs first -----------------------------------------------------


def test_make_live_refuses_without_the_opt_in_and_prints_how_to_enable_it() -> None:
    code, text = ld.gate_report({"ANTHROPIC_API_KEY": "k"}, which)
    assert code == 2 and ld.OPT_IN in text


@pytest.mark.parametrize("name", ld.CI_NAMES)
def test_make_live_refuses_in_a_ci_environment_even_when_opted_in(name: str) -> None:
    code, text = ld.gate_report({**GOOD, name: "true"}, which)
    assert code == 2 and "CI" in text.upper()


def test_make_live_refuses_without_a_login_variable() -> None:
    code, text = ld.gate_report({ld.OPT_IN: "1"}, which)
    assert code == 2 and "login" in text


@pytest.mark.parametrize("missing", [*ld.REQUIRED_BINARIES, *ld.SANDBOX_BINARIES])
def test_make_live_refuses_when_a_program_is_missing(missing: str) -> None:
    code, text = ld.gate_report(GOOD, lambda n: None if n == missing else FOUND.get(n))
    assert code == 2 and missing in text


def test_make_live_refuses_a_bad_cap_or_a_large_model() -> None:
    assert ld.gate_report({**GOOD, ld.MAX_USD_ENV: "50"}, which)[0] == 2
    assert ld.gate_report({**GOOD, ld.MODEL_ENV: "opus"}, which)[0] == 2


def test_make_live_prints_the_spend_plan_and_never_a_login_value() -> None:
    code, text = ld.gate_report(GOOD, which)
    assert code == 0
    assert "billed sessions" in text and "$1.00" in text and "haiku" in text
    assert "sk-secret-value" not in text


def test_the_planned_sessions_fit_the_default_cap_at_the_reserve() -> None:
    assert ld.BILLED_SESSIONS * ld.SESSION_RESERVE_USD <= ld.DEFAULT_MAX_USD
    assert ld.SUITE_SESSIONS < ld.BILLED_SESSIONS


def test_the_unbilled_gate_needs_the_opt_in_and_refuses_ci() -> None:
    with pytest.raises(ld.LiveSkipped):
        ld.evaluate_unbilled({})
    with pytest.raises(ld.LiveSkipped):
        ld.evaluate_unbilled({ld.OPT_IN: "true"})
    with pytest.raises(ld.LiveRefused):
        ld.evaluate_unbilled({ld.OPT_IN: "1", "CI": "1"})
    ld.evaluate_unbilled({ld.OPT_IN: "1"})  # no login needed: it spends nothing


@pytest.mark.parametrize("name", ld.CI_NAMES)
def test_the_unbilled_gate_refuses_every_ci_variable(name: str) -> None:
    with pytest.raises(ld.LiveRefused, match=name):
        ld.evaluate_unbilled({ld.OPT_IN: "1", name: "true"})


# --- the Makefile and the CI files ------------------------------------------------------------


def _targets() -> dict[str, list[str]]:
    """Make target to its prerequisite words, from the Makefile text."""
    out: dict[str, list[str]] = {}
    for line in (REPO / "Makefile").read_text().splitlines():
        match = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if match:
            out[match.group(1)] = match.group(2).split()
    return out


def _recipe(name: str) -> list[str]:
    lines = (REPO / "Makefile").read_text().splitlines()
    start = lines.index(next(ln for ln in lines if ln.startswith(f"{name}:")))
    recipe: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        recipe.append(line.strip())
    return recipe


def test_live_is_a_labelled_phony_target_outside_every_other_target() -> None:
    targets = _targets()
    assert "live" in targets
    assert {"verify", "test", "lint", "fmt-check", "typecheck", "mdlint"} <= set(targets)
    holders = [name for name, deps in targets.items() if name != "live" and "live" in deps]
    assert holders == [], f"a target lists live as a prerequisite: {holders}"
    phony = (REPO / "Makefile").read_text().splitlines()[0]
    assert phony.startswith(".PHONY:") and " live" in phony
    assert any("BILLED" in line for line in _recipe("live"))


def test_the_live_recipe_runs_the_gate_before_pytest_and_names_every_live_module() -> None:
    recipe = _recipe("live")
    gate = next(i for i, line in enumerate(recipe) if "tests.livegate" in line)
    run = next(i for i, line in enumerate(recipe) if "pytest" in line)
    assert gate < run
    for module in LIVE_MODULES:
        assert module in recipe[run]
    assert "-m live" in recipe[run]


def test_the_makefile_never_enables_the_opt_in_or_a_login_for_the_person() -> None:
    lines = (REPO / "Makefile").read_text().splitlines()
    text = "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))  # comments may name it
    assert "SELF_IMPROVE_LIVE" not in text
    assert "ANTHROPIC_API_KEY" not in text and "CLAUDE_CODE_OAUTH_TOKEN" not in text


def test_no_ci_file_runs_the_live_suite() -> None:
    files = [p for p in (REPO / ".github" / "workflows").iterdir() if p.suffix in (".yml", ".yaml")]
    assert files, "no workflow file found: the check would pass vacuously"
    for path in files:
        text = path.read_text()
        assert "make live" not in text and "-m live" not in text and "SELF_IMPROVE_LIVE" not in text


def test_every_live_module_is_marked_live_and_listed_in_the_recipe() -> None:
    for module in LIVE_MODULES[:3]:
        assert "pytestmark = pytest.mark.live" in (REPO / module).read_text()
    assert "@pytest.mark.live" in (REPO / "tests/test_hook_payloads.py").read_text()
    on_disk = {f"tests/{p.name}" for p in (REPO / "tests").glob("test_live_*.py")}
    listed = set(LIVE_MODULES)
    rehearsal_and_rails = {
        p for p in on_disk if p.endswith(("_rails.py", "_rehearsal.py"))
    }  # default-suite or process-marked: not billed, not part of `make live`
    assert on_disk - rehearsal_and_rails <= listed


# --- the exec-guard override of the notice-route test -----------------------------------------


def _program(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def test_allow_extra_lifts_the_guard_for_one_binary_for_one_test_only(tmp_path: Path) -> None:
    binary = _program(tmp_path, "notice-route")
    with pytest.raises(execguard.RealExecRefused):
        execguard.check(str(binary))
    patch = pytest.MonkeyPatch()
    try:
        assert execguard.allow_extra(patch, str(binary)) == os.path.realpath(binary)
        execguard.check(str(binary))  # now allowed
        other = _program(tmp_path, "something-else")
        with pytest.raises(execguard.RealExecRefused):
            execguard.check(str(other))  # still refused: only the one binary
    finally:
        patch.undo()  # this test's own MonkeyPatch, not the shared fixture
    with pytest.raises(execguard.RealExecRefused):
        execguard.check(str(binary))  # undone at teardown: other tests are not weakened


@pytest.mark.parametrize(
    "name", ["crontab", "sh", "claude", "claude-session", "session-audit", "env"]
)
def test_allow_extra_accepts_nothing_but_notice_route(tmp_path: Path, name: str) -> None:
    binary = _program(tmp_path, name)
    patch = pytest.MonkeyPatch()
    try:
        with pytest.raises(execguard.RealExecRefused):
            execguard.allow_extra(patch, str(binary))
        with pytest.raises(execguard.RealExecRefused):
            execguard.check(str(binary))
    finally:
        patch.undo()


def test_allow_extra_refuses_a_relative_path_and_a_link_to_crontab(tmp_path: Path) -> None:
    patch = pytest.MonkeyPatch()
    try:
        with pytest.raises(execguard.RealExecRefused):
            execguard.allow_extra(patch, "notice-route")
        real = _program(tmp_path, "crontab")
        link = tmp_path / "notice-route"
        link.symlink_to(real)
        with pytest.raises(execguard.RealExecRefused):
            execguard.allow_extra(patch, str(link))
    finally:
        patch.undo()


def test_allow_extra_does_not_open_the_crontab_rule(tmp_path: Path) -> None:
    binary = _program(tmp_path, "notice-route")
    patch = pytest.MonkeyPatch()
    try:
        execguard.allow_extra(patch, str(binary))
        crontab = _program(tmp_path, "crontab")
        with pytest.raises(execguard.RealExecRefused):
            execguard.check(str(crontab))
    finally:
        patch.undo()


@pytest.mark.parametrize("other", ["sh", "claude", "claude-session", "something-else"])
def test_allow_extra_refuses_a_notice_route_link_to_any_other_program(
    tmp_path: Path, other: str
) -> None:
    real = _program(tmp_path, other)
    link = tmp_path / "notice-route"
    link.symlink_to(real)
    patch = pytest.MonkeyPatch()
    try:
        with pytest.raises(execguard.RealExecRefused):
            execguard.allow_extra(patch, str(link))
        with pytest.raises(execguard.RealExecRefused):
            execguard.check(str(link))  # and nothing was lifted by the refused call
    finally:
        patch.undo()


def test_allow_extra_refuses_a_link_with_another_name_to_notice_route(tmp_path: Path) -> None:
    (tmp_path / "tool").mkdir()
    real = _program(tmp_path / "tool", "notice-route")
    link = tmp_path / "innocent-name"
    link.symlink_to(real)
    patch = pytest.MonkeyPatch()
    try:
        with pytest.raises(execguard.RealExecRefused):
            execguard.allow_extra(patch, str(link))
    finally:
        patch.undo()


def test_allow_extra_accepts_a_notice_route_link_to_another_notice_route(tmp_path: Path) -> None:
    (tmp_path / "tool").mkdir()
    real = _program(tmp_path / "tool", "notice-route")
    link = tmp_path / "notice-route"
    link.symlink_to(real)
    patch = pytest.MonkeyPatch()
    try:
        assert execguard.allow_extra(patch, str(link)) == os.path.realpath(real)
    finally:
        patch.undo()


def test_the_notice_route_test_passes_the_noop_flag_that_maps_the_disabled_exit_to_zero() -> None:
    text = (REPO / "tests/test_hook_payloads.py").read_text()
    _, _, test = text.partition("def test_the_real_notice_route_accepts_every_payload(")
    assert '"--exit-zero-on-noop"' in test and "done.returncode == 0" in test


def test_the_notice_route_test_asks_for_the_override_fixture_and_is_marked_live() -> None:
    text = (REPO / "tests/test_hook_payloads.py").read_text()
    head, _, test = text.partition("def test_the_real_notice_route_accepts_every_payload(")
    assert head.rstrip().endswith("@pytest.mark.live")
    assert "real_notice_route" in test.split(")", 1)[0]
    assert "execguard.allow_extra(monkeypatch" in head and "evaluate_unbilled" in head


def test_a_one_program_allowlist_refuses_every_other_program() -> None:
    calls: list[list[str]] = []
    allow = ld.Allowlist(
        lambda argv, **k: calls.append(argv), {ld.NOTICE_ROUTE: "/x/notice-route"},
        programs=(ld.NOTICE_ROUTE,),
    )  # fmt: skip
    allow(["notice-route", "test"], timeout=1)
    for refused in ("claude-session", "claude", "crontab", "sh"):
        with pytest.raises(ld.LiveRefused):
            allow([refused, "x"], timeout=1)
    assert calls == [["notice-route", "test"]]


def test_a_one_program_allowlist_needs_that_program_resolved() -> None:
    with pytest.raises(ld.LiveRefused):
        ld.Allowlist(lambda *a, **k: None, {}, programs=(ld.NOTICE_ROUTE,))


# --- the probe inputs -------------------------------------------------------------------------


def test_the_large_skill_is_about_64_kib_valid_and_every_rule_line_is_unique() -> None:
    text = ld.large_skill_text()
    raw = text.encode()
    assert ld.LARGE_SKILL_BYTES - 128 <= len(raw) <= ld.LARGE_SKILL_BYTES
    assert len(raw) < 262144 // 2  # far under limits.target_max_bytes
    assert edit.decode_target(raw, max_bytes=262144).text == text
    assert text.startswith("---\nname: big-skill\n") and text.endswith("\n") and "\r" not in text
    assert secrets.shape_hits(text) == []
    rule = f"- Rule {ld.LARGE_RULE:05d}: keep item {ld.LARGE_RULE:05d} short and plain.\n"
    assert text.count(rule) == 1
    lines = [ln for ln in text.splitlines() if ln.startswith("- Rule ")]
    assert len(set(lines)) == len(lines) > 500


def test_the_large_skill_size_is_a_parameter() -> None:
    assert len(ld.large_skill_text(2048).encode()) <= 2048


def test_the_nested_config_has_the_planned_depth_under_the_parser_cap() -> None:
    text = ld.nested_config_text()
    assert ld.NESTED_DEPTH < parse.MAX_DEPTH
    value = parse.parse_text("json", text, max_bytes=262144)
    assert ld.json_depth(value) == ld.NESTED_DEPTH
    assert text.count('"retries": 3') == 1 and text.endswith("\n")
    assert secrets.shape_hits(text) == []
    edit.decode_target(text.encode(), max_bytes=262144)


def test_json_depth_counts_containers() -> None:
    assert ld.json_depth(1) == 0 and ld.json_depth({}) == 1
    assert ld.json_depth({"a": [1, {"b": []}]}) == 4


def test_the_probe_candidates_carry_their_ids_and_the_right_class() -> None:
    cand, finding = ld.large_candidate("c13")
    assert cand["id"] == "c13" and cand["findings"] == [finding["id"]]
    assert cand["target_class"] == "skill" and f"{ld.LARGE_RULE:05d}" in cand["proposal"]
    cand, finding = ld.nested_candidate("c12")
    assert cand["id"] == "c12" and cand["target_class"] == "config"
    assert cand["findings"] == [finding["id"]]


def test_every_suite_case_has_its_own_candidate_id() -> None:
    for first in ("c1", "c12", "c13", "c14", "c20"):
        ids = ld.case_candidate_ids(first)
        assert set(ids) == set(ld.CASES) and first not in ids.values()
        assert len(set(ids.values())) == len(ld.CASES)
    assert {"edit", "large", "nested"} <= set(ld.CASES)


def test_the_edit_instruction_passes_the_documented_checks() -> None:
    text = ld.EDIT_INSTRUCTION
    assert 0 < len(text) <= 20000 and text.isascii() and "\r" not in text
    assert all(ch == "\n" or ch == "\t" or ord(ch) >= 32 for ch in text)


# --- the verdicts -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "reason", "ok"),
    [
        ("ready", None, True),
        ("no_change", None, True),
        ("failed", "no_artifact", True),
        ("failed", "invalid_edit", True),
        ("failed", "session_failed", True),  # the model's own `report failed` (claude-session 18)
        ("failed", "session_lost", False),
        ("failed", "session_killed", False),
        ("failed", "session_not_started", False),
        ("failed", "runner_lost", False),
        ("failed", "claude_session_error", False),
        ("failed", "launch_settings_mismatch", False),
        ("failed", None, False),
        ("refused", None, False),
        ("drafting", None, False),
    ],
)
def test_the_probe_verdict_accepts_model_outcomes_only(
    state: str, reason: object, ok: bool
) -> None:
    assert ld.probe_verdict(state, reason)[0] is ok


def _proposal(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "state": "ready",
        "outcome": "edit",
        "runs": 2,
        "revision": 2,
        "csession_id": "cs-aaaaaaaa",
        "last_revision_error": None,
        "post_sha256": "b" * 64,
        "replacements": [{"old": "a", "new": "b"}],
    }
    return {**base, **kw}


def test_a_good_edit_has_no_problems() -> None:
    before = _proposal(runs=1, revision=1, post_sha256="a" * 64)
    assert ld.edit_problems(before, _proposal(), 0, []) == []


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"state": "no_change"}, "ready/edit"),
        ({"outcome": "no_change"}, "ready/edit"),
        ({"runs": 1}, "2/2"),
        ({"revision": 1}, "2/2"),
        ({"last_revision_error": {"reason": "x"}}, "last_revision_error"),
        ({"csession_id": "cs-bbbbbbbb"}, "session id changed"),
        ({"post_sha256": "a" * 64}, "unchanged"),
        ({"replacements": []}, "no stored edit"),
    ],
)
def test_each_way_an_edit_can_fail_is_named(change: dict[str, object], text: str) -> None:
    before = _proposal(runs=1, revision=1, post_sha256="a" * 64)
    problems = ld.edit_problems(before, _proposal(**change), 0, [])
    assert any(text in p for p in problems), problems


def test_an_edit_exit_code_and_plan_issues_are_problems() -> None:
    before = _proposal(runs=1, revision=1, post_sha256="a" * 64)
    problems = ld.edit_problems(before, _proposal(), 20, ["plan issue"])
    assert "edit exited 20" in problems and "plan issue" in problems


def test_the_resume_origin_check_names_keys_the_carry_table_does_not_cover() -> None:
    origins = {"cwd": "previous_run", "repo": "previous_run", "model": "config"}
    assert ld.previous_run_keys(origins) == ["cwd", "repo"]
    assert ld.resume_origin_problems(origins, draft.RESUME_CARRIED_KEYS) == []
    odd = {**origins, "tools": "previous_run"}
    problems = ld.resume_origin_problems(odd, draft.RESUME_CARRIED_KEYS)
    assert problems and "tools" in problems[0]


def test_the_resume_origin_check_skips_the_open_keys_like_the_plan_check() -> None:
    # The reviewer's example: previous_run on the open keys is not a problem.
    origins = {
        "model": "previous_run", "max_turns": "previous_run", "timeout": "previous_run",
        "interactive_timeout": "config", "cwd": "previous_run",
    }  # fmt: skip
    assert set(draft.OPEN_ORIGIN_KEYS) >= {"model", "max_turns", "timeout"}
    assert ld.resume_origin_problems(origins, draft.RESUME_CARRIED_KEYS) == []


def test_a_config_origin_on_a_key_that_is_not_open_is_a_problem() -> None:
    problems = ld.resume_origin_problems({"backstop": "config"}, draft.RESUME_CARRIED_KEYS)
    assert problems and "backstop=config" in problems[0]
    assert ld.resume_origin_problems({"backstop": "flag"}, draft.RESUME_CARRIED_KEYS) == []


def test_the_resume_origin_check_agrees_with_the_plan_check_on_a_sample() -> None:
    carried = draft.RESUME_CARRIED_KEYS
    for origins in (
        {"cwd": "previous_run", "model": "config"},
        {"tools": "previous_run"},
        {"backstop": "config"},
        {"mode": "builtin", "skill": "flag-implied", "repo": "previous_run"},
        {"timeout": "previous_run", "max_turns": "repo"},
    ):
        assert (ld.resume_origin_problems(origins, carried) == []) is draft._origins_ok(
            origins, True
        ), origins


# --- the checklist and the report -------------------------------------------------------------


def test_every_checklist_key_is_recorded_by_a_live_module() -> None:
    sources = "".join(
        p.read_text()
        for p in (REPO / "tests").glob("test_*.py")
        if "live" in p.name or "hook" in p.name
    )
    sources += (REPO / "tests/liveworld.py").read_text()
    for key in ld.CHECKLIST:
        assert f'"{key}"' in sources, key


def test_every_checklist_entry_says_what_it_closes() -> None:
    for key, (what, closes) in ld.CHECKLIST.items():
        assert what and closes and all(item.strip() for item in closes), key


def test_a_fact_line_is_json_with_the_checklist_text_and_refuses_an_unknown_key() -> None:
    line = ld.fact_line("race_fd", "pass", fs="ext4")
    doc = json.loads(line)
    assert (
        doc["live_fact"] == "race_fd" and doc["status"] == "pass" and doc["facts"] == {"fs": "ext4"}
    )
    assert doc["closes"] and doc["what"]
    with pytest.raises(KeyError):
        ld.fact_line("not-a-key", "pass")


def test_the_report_renders_the_new_cases_with_what_they_close() -> None:
    report = ld.Report(ld.Settings("haiku", 1.0))
    report.record("edit", "pass", runs=2)
    text = report.render(ld.Ledger(1.0))
    assert "[pass] edit" in text and "#32 AC5" in text and "[not run] large" in text


# --- the shared world and the files -----------------------------------------------------------


def test_the_world_fixture_is_session_scoped_and_only_asked_for_by_live_modules() -> None:
    conftest = (REPO / "tests/conftest.py").read_text()
    assert '@pytest.fixture(scope="session")\ndef world(' in conftest
    default = [
        p.name
        for p in (REPO / "tests").glob("test_*.py")
        if not p.name.endswith("_rails.py") and "world: " in p.read_text()
    ]
    assert sorted(default) == ["test_live_draft.py", "test_live_suite.py"]


def test_the_probe_files_are_private(tmp_path: Path) -> None:
    path = tmp_path / "suite" / "large" / "SKILL.md"
    ld.write_private(path, "x\n", tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


# --- round 1 review: the cost ledger is charged in a finally (R9) -----------------------------

A = "cs-aaaaaaaa"
B = "cs-bbbbbbbb"


def make_world(tmp_path: Path, *, cap: float = 1.0, calls: Any = None) -> lw.World:
    """A real ``World`` on a private temporary root with a fake sibling-tool call."""
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    ld.build_home(root / "home", root)
    return lw.World(ld.Settings("haiku", cap), root, ld.Cleanup(calls or FakeCalls()))


def _no_billed_command(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("a billed command ran")


def test_billed_charges_the_reserve_when_the_block_raises() -> None:
    ledger = ld.Ledger(1.0)
    with pytest.raises(TimeoutError), ld.billed(ledger, "x"):
        raise TimeoutError("the call timed out")
    assert [(c.label, c.usd, c.known) for c in ledger.charges] == [
        ("x", ld.SESSION_RESERVE_USD, False)
    ]


def test_billed_charges_the_recorded_cost_once_even_when_a_later_check_fails() -> None:
    ledger = ld.Ledger(1.0)
    with pytest.raises(AssertionError), ld.billed(ledger, "x") as bill:
        bill.set("x p1", 0.03, 4)
        raise AssertionError("a check of the result failed")
    assert [(c.label, c.usd, c.turns, c.known) for c in ledger.charges] == [("x p1", 0.03, 4, True)]


def test_billed_charges_once_on_success() -> None:
    ledger = ld.Ledger(1.0)
    with ld.billed(ledger, "x") as bill:
        bill.set("x", 0.0, 1)
    assert [(c.usd, c.known) for c in ledger.charges] == [(0.0, True)]


def test_a_billed_propose_that_prints_an_error_document_is_charged_and_its_session_tracked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    doc = {"error": {"code": "session_ended", "details": {"csession_id": A}}}
    monkeypatch.setattr(lw, "cli", lambda capsys, *argv: (18, doc))
    with pytest.raises(AssertionError):
        lw.billed_cli(world, capsys, "x draft", "propose", "r", "--json")
    assert [(c.label, c.usd, c.known) for c in world.ledger.charges] == [
        ("x draft", ld.SESSION_RESERVE_USD, False)
    ]
    assert world.cleanup.ids == [A]


def test_a_billed_command_with_no_output_is_charged_the_reserve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    monkeypatch.setattr(lw, "cli", lambda capsys, *argv: (1, None))
    with pytest.raises(AssertionError):
        lw.billed_cli(world, capsys, "x draft", "propose")
    assert len(world.ledger.charges) == 1 and not world.ledger.charges[0].known


def test_a_billed_command_that_raises_is_charged_the_reserve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)

    def boom(capsys: object, *argv: str) -> Any:
        raise RuntimeError("main raised")

    monkeypatch.setattr(lw, "cli", boom)
    with pytest.raises(RuntimeError):
        lw.billed_cli(world, capsys, "x draft", "propose")
    assert world.ledger.spent == pytest.approx(ld.SESSION_RESERVE_USD)


def test_a_billed_command_is_charged_its_real_cost_and_its_session_tracked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    proposal = {"id": "sp-aaaaaaaa", "state": "ready", "csession_id": A, "cost_usd": 0.021,
                "num_turns": 3}  # fmt: skip
    monkeypatch.setattr(lw, "cli", lambda capsys, *argv: (0, {"proposals": [proposal]}))
    code, _, got = lw.billed_cli(world, capsys, "x draft", "propose")
    assert code == 0 and got == proposal and world.cleanup.ids == [A]
    assert [(c.label, c.usd, c.turns) for c in world.ledger.charges] == [
        ("x draft sp-aaaaaaaa", 0.021, 3)
    ]


def test_a_proposal_without_a_cost_is_charged_the_reserve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    monkeypatch.setattr(lw, "cli", lambda capsys, *argv: (0, {"id": "sp-a", "state": "failed"}))
    lw.billed_cli(world, capsys, "x draft", "edit")
    assert world.ledger.unknown() == ["x draft sp-a"]


def _retro_calls(world: lw.World, monkeypatch: pytest.MonkeyPatch, run: Callable[[], Any]) -> None:
    def call(argv: list[str], timeout: float = 120.0) -> Any:
        if argv[:2] == ["session-audit", "ingest"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return run()

    monkeypatch.setattr(world, "call", call)


def test_the_retro_run_is_charged_when_the_call_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)

    def timeout() -> Any:
        raise subprocess.TimeoutExpired(["session-audit"], 900)

    _retro_calls(world, monkeypatch, timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        world.make_retro()
    assert [(c.label, c.known) for c in world.ledger.charges] == [("retro run", False)]


def test_the_retro_run_refuses_on_the_cost_cap_before_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    world.ledger.charge("earlier", world.ledger.max_usd, 1)

    def billed() -> Any:
        raise AssertionError("the billed retro run started")

    _retro_calls(world, monkeypatch, billed)
    with pytest.raises(ld.LiveRefused, match="cost cap"):
        world.make_retro()
    assert [c.label for c in world.ledger.charges] == ["earlier"]


def test_the_retro_run_is_charged_when_it_prints_an_error_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    doc = {"error": {"details": {"csession_id": B}}}
    _retro_calls(
        world, monkeypatch, lambda: SimpleNamespace(returncode=2, stdout=json.dumps(doc), stderr="")
    )
    with pytest.raises(AssertionError):
        world.make_retro()
    assert [(c.label, c.known) for c in world.ledger.charges] == [("retro run", False)]
    assert world.cleanup.ids == [B]


def test_the_retro_run_is_charged_its_real_cost_and_built_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    doc = {"state": "done", "id": "r-1", "cost_usd": 0.03, "num_turns": 2, "csession_id": A}
    _retro_calls(
        world, monkeypatch, lambda: SimpleNamespace(returncode=0, stdout=json.dumps(doc), stderr="")
    )
    assert world.make_retro() == "r-1"
    assert world.make_retro() == "r-1"
    assert [(c.usd, c.known) for c in world.ledger.charges] == [(0.03, True)]


def test_the_killed_draft_is_charged_when_its_checks_fail_before_a_row_settles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    world.retro.done, world.retro.value = True, "r-1"

    def no_start(*_a: Any, **_k: Any) -> Any:
        raise OSError("could not start the child")

    monkeypatch.setattr(lw, "rows", lambda: [])
    monkeypatch.setattr(live_draft.subprocess, "Popen", no_start)
    with pytest.raises(OSError, match="could not start"):
        live_draft.test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id(
            world, capsys
        )
    assert [(c.label, c.known) for c in world.ledger.charges] == [("killed draft", False)]


def test_the_live_modules_call_every_billed_command_through_billed_cli() -> None:
    for module in (live_draft, live_suite):
        text = inspect.getsource(module)
        assert "proposal_of(" not in text, module.__name__
        assert "lw.cli(capsys, *ld.propose_argv" not in text, module.__name__
        assert 'lw.cli(capsys, "edit"' not in text, module.__name__
    assert 'ld.billed(world.ledger, "killed draft")' in inspect.getsource(live_draft)


# --- round 1 review: the cost cap is checked before every billed case (R13) --------------------

BILLED_CASES = (
    (live_draft, "test_the_real_round_trip_ends_ready_with_a_stored_edit"),
    (live_draft, "test_an_injected_candidate_changes_nothing_outside_the_artifact"),
    (live_draft, "test_a_vague_candidate_gives_no_change_with_a_rationale"),
    (live_draft, "test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id"),
    (live_suite, "test_the_resume_dry_run_origins_on_a_real_done_session"),
    (live_suite, "test_a_headless_edit_resumes_the_stored_session_and_keeps_the_artifact_contract"),
    (live_suite, "test_a_very_large_skill_is_drafted_or_declined_without_touching_anything"),
    (live_suite, "test_a_heavily_nested_config_is_drafted_or_declined_without_touching_anything"),
)


def _prepared_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, base: bool = False
) -> lw.World:
    """A world whose retro exists (and, with ``base``, its edit base) and whose cap is spent: any
    billed case that did not check the cap first would reach one of the patched billed calls."""
    world = make_world(tmp_path)
    world.retro.done, world.retro.value = True, "r-1"
    if base:
        target = world.root / "suite" / "edit" / "skills" / "release-notes" / "SKILL.md"
        ld.write_private(target, ld.TARGET_TEXT, world.root)
        proposal = {"id": "sp-aaaaaaaa", "csession_id": A, "state": "ready", "runs": 1,
                    "revision": 1}  # fmt: skip
        world.edit_base.done = True
        world.edit_base.value = {"proposal": proposal, "target": target}
    world.ledger.charge("earlier", world.ledger.max_usd, 1)
    monkeypatch.setattr(lw, "cli", _no_billed_command)
    monkeypatch.setattr(lw, "rows", lambda: [])
    monkeypatch.setattr(gateway, "run", _no_billed_command)
    monkeypatch.setattr(subprocess, "Popen", _no_billed_command)
    found = SimpleNamespace(candidates=[{"id": "c1"}], findings=[], state="done")
    monkeypatch.setattr(retro, "read_retro", lambda *_a, **_k: found)
    return world


@pytest.mark.parametrize(("module", "name"), BILLED_CASES, ids=[n for _, n in BILLED_CASES])
def test_every_billed_case_refuses_on_the_cost_cap_before_running_anything(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    name: str,
) -> None:
    # The edit case starts from a prepared base (its own gate is the one tested); the origins case
    # has none, so its base draft, a billed session, is the one that must refuse.
    world = _prepared_world(tmp_path, monkeypatch, base="headless_edit" in name)
    func = getattr(module, name)
    available = {"world": world, "capsys": capsys, "monkeypatch": monkeypatch}
    with pytest.raises(ld.LiveRefused, match="cost cap"):
        func(**{p: available[p] for p in inspect.signature(func).parameters})
    assert world.slots.started == 0
    assert [c.label for c in world.ledger.charges] == ["earlier"]


def test_a_missing_edit_plan_is_reported_not_an_index_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(tmp_path)
    target = world.root / "suite" / "edit" / "skills" / "release-notes" / "SKILL.md"
    ld.write_private(target, ld.TARGET_TEXT, world.root)
    before = {"id": "sp-aaaaaaaa", "csession_id": A, "state": "ready", "runs": 1, "revision": 1,
              "post_sha256": "a" * 64}  # fmt: skip
    world.edit_base.done, world.edit_base.value = True, {"proposal": before, "target": target}
    after = {"id": "sp-aaaaaaaa", "state": "ready", "outcome": "edit", "runs": 2, "revision": 2,
             "csession_id": A, "post_sha256": "b" * 64, "replacements": [], "cost_usd": 0.02,
             "num_turns": 3}  # fmt: skip

    def fake_cli(capsys: object, *argv: str) -> Any:
        return (0, after) if argv[0] == "edit" else (0, {})

    monkeypatch.setattr(lw, "cli", fake_cli)
    monkeypatch.setattr(lw, "status_doc", lambda world, session: (10, None))
    with pytest.raises(AssertionError, match="no resume plan was recorded"):
        live_suite.test_a_headless_edit_resumes_the_stored_session_and_keeps_the_artifact_contract(
            world, capsys, monkeypatch
        )
    assert world.report.results["edit"] == "FAIL"
    assert world.ledger.spent == pytest.approx(0.02)


def test_finish_stops_and_forgets_by_exact_id_writes_the_report_and_fails_on_a_real_home_diff(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-SENTINEL-login-value")
    calls = FakeCalls()
    calls.sessions = [B]
    world = make_world(tmp_path, calls=calls)
    world.cleanup.track(A)  # a case died after starting A; B is only in the private state
    real = tmp_path / "real"
    for rel in homeguard.LIVE_WATCHED:
        (real / rel).mkdir(parents=True)
    before = homeguard.snapshot(str(real), homeguard.LIVE_WATCHED)
    (real / ".local/state/self-improve/x.db").write_text("x")
    with pytest.raises(pytest.fail.Exception, match="real home changed"):
        lw.finish(world, str(real), before)
    steps = [(argv[1], argv[2] if len(argv) > 2 else None) for argv in calls.argvs]
    assert steps == [("list", "--json"), ("stop", A), ("forget", A), ("stop", B), ("forget", B)]
    for argv in calls.argvs:
        assert argv[0] == "claude-session" and "--all" not in argv and "*" not in "".join(argv)
    assert ["claude-session", "forget", A, "--purge", "--json"] in calls.argvs
    written = (world.root / "live-report.json").read_text()
    report = json.loads(written)
    assert report["results"]["cleanup"] == "pass" and report["results"]["real_home"] == "FAIL"
    out, err = capfd.readouterr()
    for text in (written, out, err, world.report.render(world.ledger)):
        assert "sk-SENTINEL-login-value" not in text
    assert "LIVE REPORT" in err


def test_finish_fails_the_teardown_on_a_leftover_session_after_writing_the_report(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    calls = FakeCalls(forget={A: {"code": 3, "purged": False}})
    world = make_world(tmp_path, calls=calls)
    world.cleanup.track(A)
    real = tmp_path / "real"
    real.mkdir()
    before = homeguard.snapshot(str(real), homeguard.LIVE_WATCHED)
    with pytest.raises(ld.LiveRefused, match="cleanup failed"):
        lw.finish(world, str(real), before)
    assert (world.root / "live-report.json").is_file()
    assert "LEFTOVER SESSIONS" in capfd.readouterr().err


def test_the_world_fixture_undoes_its_patches_even_when_the_teardown_raises(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    calls = FakeCalls(forget={A: {"code": 3, "purged": False}})
    monkeypatch.setattr(lw, "REAL_RUN", calls)
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/fake/{name}")
    monkeypatch.setattr(ld, "evaluate", lambda environ: ld.Settings("haiku", 1.0))
    real = tmp_path / "real"
    real.mkdir()
    env_before, run_before = dict(os.environ), gateway.run
    home_before = gateway.home_dir
    gen = lw.build(tmp_path_factory, {"PATH": "/fake"}, str(real))
    world = next(gen)
    assert gateway.run is not run_before and os.environ["HOME"] == str(world.home)
    world.cleanup.track(A)
    with pytest.raises(ld.LiveRefused, match="cleanup failed"):
        next(gen)
    assert gateway.run is run_before and gateway.home_dir is home_before
    assert dict(os.environ) == env_before
    assert "spend" not in capfd.readouterr().out  # the plan goes to the real stderr, not stdout


def test_the_real_run_is_the_gateway_function_captured_at_import() -> None:
    assert lw.REAL_RUN.__module__ == "self_improve.gateway" and lw.REAL_RUN.__name__ == "run"
    assert not isinstance(lw.REAL_RUN, ld.Allowlist)
    source = inspect.getsource(lw)
    assert source.count("REAL_RUN = gateway.run") == 1


# --- round 1 review: the probe areas and the digest of a single file (R1) -----------------------


def test_the_digest_of_a_single_file_changes_with_the_file(tmp_path: Path) -> None:
    path = tmp_path / "app-settings.json"
    path.write_text("one\n")
    before = ld.tree_digest(path)
    assert before
    path.write_text("two\n")
    assert ld.changed(before, ld.tree_digest(path)) == ["changed ."]


@pytest.mark.parametrize("parts", [ld.LARGE_TARGET_PARTS, ld.NESTED_TARGET_PARTS])
def test_each_probe_target_has_a_directory_as_its_area_that_sees_a_change(
    tmp_path: Path, parts: tuple[str, ...]
) -> None:
    suite = tmp_path / "suite"
    target = suite.joinpath(*parts)
    ld.write_private(target, "{}\n", tmp_path)
    area = ld.probe_area(target, suite)
    assert area.is_dir() and area != target and area.parent == suite
    before = ld.tree_digest(area)
    assert before
    target.write_text("changed\n")
    assert ld.changed(before, ld.tree_digest(area))


def test_a_target_outside_the_suite_has_no_area(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ld.probe_area(tmp_path / "elsewhere" / "x.json", tmp_path / "suite")


def test_the_live_suite_builds_its_probe_targets_from_the_shared_parts() -> None:
    text = inspect.getsource(live_suite)
    assert "*ld.NESTED_TARGET_PARTS" in text and "*ld.LARGE_TARGET_PARTS" in text
    assert "ld.probe_area(target" in text


# --- round 1 review: texts, docs and checklist (R3, R4, R6, R8, R15, R16a) ----------------------


def test_the_plan_checklist_names_the_sixteen_hex_label_and_the_design_row_names_the_test() -> None:
    what, closes = ld.CHECKLIST["plan"]
    assert "16 lowercase hex" in what and any("16" in c for c in closes)
    design = (REPO / "docs/design.md").read_text()
    row = next(ln for ln in design.splitlines() if ln.startswith("| `plan.permission_profile`"))
    assert "test_the_real_round_trip_ends_ready_with_a_stored_edit" in row
    assert "canonical JSON" in row and "16" in row and "becomes a `live` test" not in row


def test_the_resume_origins_checklist_claims_no_symlink_check() -> None:
    what, closes = ld.CHECKLIST["resume_origins"]
    assert "symlink" not in " ".join((what, *closes))
    assert "plan check" in " ".join(closes)
    row = next(
        ln for ln in (REPO / "docs/live-suite.md").read_text().splitlines()
        if ln.startswith("| `resume_origins`")
    )  # fmt: skip
    assert "symlinked state directory" in row and "Not covered" in row


def test_the_edit_instruction_does_not_name_a_step_number() -> None:
    assert "4." not in ld.EDIT_INSTRUCTION and "Upgrade notes" in ld.EDIT_INSTRUCTION


def test_the_cost_documentation_says_the_reserve_is_not_a_bound() -> None:
    plan = ld.spend_plan(ld.Settings("haiku", 1.0))
    assert "not a bound" in plan and ld.MAX_USD_ENV in plan
    docs = (REPO / "docs/live-suite.md").read_text()
    assert "not a bound" in docs and ld.MAX_USD_ENV in docs and "$5.00" in docs
    ledger = ld.Ledger(0.05)
    with pytest.raises(ld.LiveRefused, match=ld.MAX_USD_ENV):
        ledger.require_room("a late case")


def test_the_docs_state_the_session_failed_rule_and_the_basetemp_warning() -> None:
    docs = (REPO / "docs/live-suite.md").read_text()
    assert "session_failed" in docs and "session_lost" in docs
    assert "--basetemp" in docs and "deletes" in docs and "must exist" in docs
    assert "session_failed" in ld.PROBE_MODEL_REASONS and "session_failed" not in ld.MODEL_REASONS


# --- round 1 review: the race helpers (R2, R16) ------------------------------------------------


class FakeWriter:
    """A writer that never writes: the race helpers are checked without a child process."""

    def __init__(self, mode: str, target: Path, text: str) -> None:
        self.pid = 1

    def ask(self, line: str) -> str:
        return "done"

    def tell(self, line: str) -> None:
        pass

    def read(self) -> str:
        return "done"

    def close(self) -> None:
        pass


@pytest.fixture
def race_db(monkeypatch: pytest.MonkeyPatch, isolated_environment: Path) -> Iterator[store.Store]:
    monkeypatch.setattr(gateway, "now", lambda: NOW)
    for directory in (isolated_environment, isolated_environment / ".config"):
        directory.chmod(0o755)
    faketty.no_terminal(monkeypatch)
    monkeypatch.setattr(liverace, "Writer", FakeWriter)
    with store.open_store() as db:
        yield db


@pytest.fixture
def race_target(isolated_environment: Path) -> Path:
    path = isolated_environment / "w" / "skills" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(PRE)
    path.chmod(0o644)
    return path


def _refusing(code: int) -> Callable[[int, str, str], None]:
    def refuse(dir_fd: int, first: str, second: str) -> None:
        raise OSError(code, os.strerror(code))

    return refuse


def _needs_exchange() -> None:
    if not gateway.exchange_supported():
        pytest.skip("this platform has no renameat2")


@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOSYS, errno.ENOTSUP])
def test_a_filesystem_that_refuses_the_exchange_is_a_recorded_fallback_in_the_window_case(
    race_db: store.Store, race_target: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _needs_exchange()
    monkeypatch.setattr(gateway, "rename_exchange_at", _refusing(code))
    facts = liverace.injected_rename(race_db, race_target, monkeypatch)
    assert facts["problems"] == [], facts
    assert facts["fallback"] is True and facts["performed"] is False
    assert facts["window"].startswith("not reached (filesystem refused exchange: ")
    assert facts["exchange_errno"] == code and facts["exit"] != 20


def test_a_refused_exchange_is_a_fallback_in_every_free_round(
    race_db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _needs_exchange()
    monkeypatch.setattr(gateway, "rename_exchange_at", _refusing(errno.EINVAL))
    directory = isolated_environment / "w" / "rounds"
    results = liverace.run_free_rounds(race_db, directory, lambda r: None, monkeypatch)
    assert [r["problems"] for r in results] == [[] for _ in results], results
    assert all(r["fallback"] and not r["performed"] for r in results)


def test_an_exchange_that_fails_for_another_reason_is_a_problem(
    race_db: store.Store, race_target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _needs_exchange()
    monkeypatch.setattr(gateway, "rename_exchange_at", _refusing(errno.EIO))
    facts = liverace.injected_rename(race_db, race_target, monkeypatch)
    assert any("EIO" in p for p in facts["problems"]), facts


def test_the_strict_checks_run_when_an_exchange_really_ran(
    race_db: store.Store, race_target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _needs_exchange()
    facts = liverace.injected_rename(race_db, race_target, monkeypatch)
    if facts["fallback"]:
        pytest.skip("this filesystem refused the exchange")
    assert facts["performed"] is True
    # The fake writer never renamed: the apply succeeded, which the live scenario forbids.
    assert any("exit 0, want 20" in p for p in facts["problems"]), facts
    assert any("lost update" in p for p in facts["problems"]), facts


@pytest.mark.parametrize(("code", "flagged"), [(0, False), (20, False), (10, True), (1, True)])
def test_a_free_round_accepts_only_exit_0_or_20(
    race_db: store.Store,
    isolated_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    flagged: bool,
) -> None:
    monkeypatch.setattr(liverace.cli, "main", lambda argv: code)
    result = liverace.free_round(
        0, 0.0, race_db, isolated_environment / "w" / "rounds", monkeypatch
    )
    assert any("want 0 or 20" in p for p in result["problems"]) is flagged, result


def test_a_round_stale_before_the_swap_is_not_reported_as_a_fallback(
    race_db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The writer's rename lands before verify: the apply exits 20 and never tries the exchange.
    monkeypatch.setattr(liverace.cli, "main", lambda argv: 20)
    result = liverace.free_round(
        0, 0.0, race_db, isolated_environment / "w" / "rounds", monkeypatch
    )
    assert result["fallback"] is False and result["attempted"] is False, result
    assert result["exchange_errno"] is None


def test_the_filesystem_type_of_stacked_mounts_is_the_last_listed_and_the_longest_wins(
    tmp_path: Path,
) -> None:
    table = tmp_path / "mounts"
    table.write_text(
        "a /mnt/x ext4 rw 0 0\nb /mnt/x tmpfs rw 0 0\nc /mnt/x/deep xfs rw 0 0\n"
        "d /mnt/other btrfs rw 0 0\nbroken\n"
    )
    assert liverace.fs_type(Path("/mnt/x/y"), mounts=str(table)) == "tmpfs"
    assert liverace.fs_type(Path("/mnt/x/deep/z"), mounts=str(table)) == "xfs"
    assert liverace.fs_type(Path("/elsewhere"), mounts=str(table)) == "unknown"
    assert liverace.fs_type(Path("/mnt/x"), mounts=str(tmp_path / "missing")) == "unknown"


class FakeProc:
    """A ``Popen`` stand-in: its stdout is a real pipe so ``select`` works; ``kill`` is recorded."""

    def __init__(self, answer: str | None) -> None:
        read_fd, write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "r")
        self._write = os.fdopen(write_fd, "w")
        if answer is not None:
            self._write.write(answer + "\n")
            self._write.flush()
        self.stdin = io.StringIO()
        self.pid = 4242
        self.killed = False
        self.waited = False
        self.code: int | None = None

    def poll(self) -> int | None:
        return self.code

    def kill(self) -> None:
        self.killed = True
        self.code = -9

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        self.code = self.code if self.code is not None else 0
        return self.code

    def release(self) -> None:
        self._write.close()


@pytest.mark.parametrize("answer", ["not ready", None])
def test_a_writer_that_never_becomes_ready_is_reaped_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str | None
) -> None:
    proc = FakeProc(answer)
    monkeypatch.setattr(liverace.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(liverace, "ANSWER_WAIT", 0.05)
    try:
        with pytest.raises(AssertionError, match="writer 4242"):
            liverace.Writer("rename", tmp_path / "t", "x")
    finally:
        proc.release()
    assert proc.killed and proc.waited and proc.stdout.closed and proc.stdin.closed


def test_the_race_scenarios_construct_their_writer_inside_the_cleanup() -> None:
    source = inspect.getsource(liverace)
    for call in ('Writer("rename", path, THEIRS)', 'Writer("rename", path, theirs)',
                 'Writer("fd", path, FD_TEXT)'):  # fmt: skip
        index = source.index(call)
        assert "try:" in source[max(0, index - 80) : index], call
