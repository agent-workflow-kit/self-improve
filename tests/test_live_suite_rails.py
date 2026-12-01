"""The rails and helpers of the live suite (issue #42), checked with fakes in the default suite.

Nothing here starts a model, a sibling tool or ``make``: the gate that ``make live`` runs, the
Makefile text, the exec-guard override of the notice-route test, the probe builders and verdicts,
and the checklist are all plain functions and files.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

import pytest

from self_improve import draft, edit, parse, secrets

from . import execguard
from . import livedraft as ld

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


def test_live_is_a_labelled_phony_target_outside_verify_and_test() -> None:
    targets = _targets()
    assert "live" in targets
    assert "live" not in targets["verify"] and "live" not in targets["test"]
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
    for path in (REPO / ".github" / "workflows").glob("*.yml"):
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
    odd = {**origins, "timeout": "previous_run"}
    problems = ld.resume_origin_problems(odd, draft.RESUME_CARRIED_KEYS)
    assert problems and "timeout" in problems[0]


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
