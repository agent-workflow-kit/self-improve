"""The safety rails of the billed live drafting test, checked with fakes in the default suite.

Nothing here starts a model or a real sibling tool: ``tests/livedraft.py`` is exercised with
callables that stand in for ``gateway.run``.
"""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from . import livedraft as ld

GOOD = {ld.OPT_IN: "1", "ANTHROPIC_API_KEY": "k"}


# --- the opt-in gate --------------------------------------------------------------------------


def test_the_gate_skips_without_the_opt_in_variable() -> None:
    with pytest.raises(ld.LiveSkipped, match=ld.OPT_IN):
        ld.evaluate({"ANTHROPIC_API_KEY": "k"})


@pytest.mark.parametrize("value", ["", "0", "true", "yes", "2", " 1", "1 "])
def test_only_the_exact_value_one_opts_in(value: str) -> None:
    with pytest.raises(ld.LiveSkipped):
        ld.evaluate({ld.OPT_IN: value, "ANTHROPIC_API_KEY": "k"})


def test_the_gate_skips_without_a_login_variable() -> None:
    with pytest.raises(ld.LiveSkipped, match="login"):
        ld.evaluate({ld.OPT_IN: "1"})


@pytest.mark.parametrize("name", ld.CI_NAMES)
def test_the_gate_refuses_in_ci_even_when_opted_in(name: str) -> None:
    with pytest.raises(ld.LiveRefused, match="CI"):
        ld.evaluate({**GOOD, name: "true"})


def test_defaults_are_the_cheap_model_and_the_default_cap() -> None:
    got = ld.evaluate(GOOD)
    assert (got.model, got.max_usd, got.max_turns) == ("haiku", 1.00, 8)


@pytest.mark.parametrize("cap", ["0", "-1", "nan", "inf", "abc", "5.01", "1e9"])
def test_a_bad_or_oversized_cap_is_refused(cap: str) -> None:
    with pytest.raises(ld.LiveRefused):
        ld.evaluate({**GOOD, ld.MAX_USD_ENV: cap})


def test_the_cap_can_be_lowered_but_never_above_the_ceiling() -> None:
    assert ld.evaluate({**GOOD, ld.MAX_USD_ENV: "0.25"}).max_usd == 0.25
    assert ld.evaluate({**GOOD, ld.MAX_USD_ENV: "5"}).max_usd == 5.0


@pytest.mark.parametrize("model", ["-x", "a b", "a;b", "$(x)", "x" * 200, "é"])
def test_a_bad_model_name_is_refused(model: str) -> None:
    with pytest.raises(ld.LiveRefused):
        ld.evaluate({**GOOD, ld.MODEL_ENV: model})


def test_the_spend_plan_states_model_cap_and_session_count() -> None:
    text = ld.spend_plan(ld.Settings("haiku", 1.0))
    assert "haiku" in text and "$1.00" in text and "5" in text and "turns" in text


def test_the_default_selection_never_runs_live_tests() -> None:
    config = tomllib.loads(Path("pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert "not live" in config["addopts"]
    assert any(m.startswith("live:") for m in config["markers"])


def test_the_live_module_is_marked_live_and_never_in_make_verify() -> None:
    text = Path("tests/test_live_draft.py").read_text()
    assert "pytestmark = pytest.mark.live" in text
    makefile = Path("Makefile").read_text()
    assert "SELF_IMPROVE_LIVE" not in makefile and "-m live" not in makefile


def test_no_workflow_enables_the_opt_in() -> None:
    for path in Path(".github").rglob("*.y*ml") if Path(".github").exists() else []:
        assert ld.OPT_IN not in path.read_text()


# --- isolation --------------------------------------------------------------------------------


def private_env(root: Path) -> dict[str, str]:
    home = root / "home"
    return {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(home / "tmp"),
    }


def test_a_private_tree_passes(tmp_path: Path) -> None:
    env = private_env(tmp_path / "root")
    ld.check_private(str(tmp_path / "root"), env, "/home/real", env["HOME"])


@pytest.mark.parametrize("name", ["HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "TMPDIR"])
def test_a_variable_outside_the_root_is_refused(tmp_path: Path, name: str) -> None:
    env = private_env(tmp_path / "root")
    env[name] = "/home/real"
    with pytest.raises(ld.LiveRefused):
        ld.check_private(
            str(tmp_path / "root"), env, "/home/real", private_env(tmp_path / "root")["HOME"]
        )


def test_a_missing_or_relative_variable_is_refused(tmp_path: Path) -> None:
    env = private_env(tmp_path / "root")
    del env["XDG_DATA_HOME"]
    with pytest.raises(ld.LiveRefused):
        ld.check_private(str(tmp_path / "root"), env, "/home/real", env["HOME"])
    env = private_env(tmp_path / "root")
    env["XDG_CACHE_HOME"] = "relative"
    with pytest.raises(ld.LiveRefused):
        ld.check_private(str(tmp_path / "root"), env, "/home/real", env["HOME"])


def test_a_root_inside_or_around_the_real_home_is_refused(tmp_path: Path) -> None:
    env = private_env(tmp_path / "root")
    with pytest.raises(ld.LiveRefused, match="overlaps"):
        ld.check_private(str(tmp_path / "root"), env, str(tmp_path), env["HOME"])
    with pytest.raises(ld.LiveRefused, match="overlaps"):
        ld.check_private(str(tmp_path / "root"), env, str(tmp_path / "root" / "home"), env["HOME"])


def test_a_gateway_home_that_differs_from_home_is_refused(tmp_path: Path) -> None:
    env = private_env(tmp_path / "root")
    other = tmp_path / "root" / "elsewhere"
    with pytest.raises(ld.LiveRefused, match="differ"):
        ld.check_private(str(tmp_path / "root"), env, "/home/real", str(other))
    with pytest.raises(ld.LiveRefused):
        ld.check_private(str(tmp_path / "root"), env, "/home/real", "/home/real")


def test_a_symlinked_variable_into_the_real_home_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    root = tmp_path / "root"
    (root / "home").mkdir(parents=True)
    (root / "home" / "link").symlink_to(real)
    env = private_env(root)
    env["XDG_STATE_HOME"] = str(root / "home" / "link")
    with pytest.raises(ld.LiveRefused):
        ld.check_private(str(root), env, str(real), env["HOME"])


# --- the exec allowlist -----------------------------------------------------------------------


def test_the_allowlist_passes_only_the_two_siblings() -> None:
    seen: list[list[str]] = []
    allow = ld.Allowlist(
        lambda argv, **k: seen.append(argv) or "ok",
        {"claude-session": "/x/claude-session", "session-audit": "/x/session-audit"},
    )
    assert allow(["claude-session", "--version"], timeout=1) == "ok"
    assert allow(["/x/session-audit", "retro", "list"], timeout=1) == "ok"
    for bad in (["crontab", "-l"], ["/usr/bin/crontab", "-l"], ["sh", "-c", "x"], ["claude"],
                ["/elsewhere/claude-session", "list"], []):  # fmt: skip
        with pytest.raises(ld.LiveRefused):
            allow(bad, timeout=1)
    assert len(seen) == 2


def test_the_allowlist_needs_both_siblings_resolved() -> None:
    with pytest.raises(ld.LiveRefused):
        ld.Allowlist(lambda *a, **k: None, {"claude-session": "/x/claude-session"})


# --- the cost cap -----------------------------------------------------------------------------


def test_a_session_needs_room_under_the_cap() -> None:
    ledger = ld.Ledger(max_usd=0.25)
    ledger.require_room("a")
    ledger.charge("a", 0.12, 3)
    ledger.require_room("b")  # 0.12 + 0.10 <= 0.25
    ledger.charge("b", 0.05, 2)
    with pytest.raises(ld.LiveRefused, match="cost cap"):
        ledger.require_room("c")  # 0.17 + 0.10 > 0.25
    assert ledger.spent == pytest.approx(0.17)


def test_an_unknown_cost_charges_the_reserve_and_is_listed() -> None:
    ledger = ld.Ledger(max_usd=1.0)
    for bad in (None, -1.0, True, "0.1"):
        ledger.charge(f"s-{bad}", bad, None)  # type: ignore[arg-type]
    assert ledger.spent == pytest.approx(4 * ld.SESSION_RESERVE_USD)
    assert len(ledger.unknown()) == 4


def test_the_default_cap_covers_the_planned_sessions_with_room_to_spare() -> None:
    ledger = ld.Ledger(max_usd=ld.DEFAULT_MAX_USD)
    for i in range(ld.BILLED_SESSIONS):
        ledger.require_room(str(i))
        ledger.charge(str(i), None, None)  # worst case: every cost unknown
    assert ledger.spent <= ledger.max_usd


def test_a_cap_below_the_plan_stops_the_run_before_a_session_starts() -> None:
    ledger = ld.Ledger(max_usd=0.15)
    ledger.require_room("1")
    ledger.charge("1", None, None)
    with pytest.raises(ld.LiveRefused):
        ledger.require_room("2")


# --- cleanup ----------------------------------------------------------------------------------


class FakeCalls:
    def __init__(self, forget: dict[str, Any] | None = None) -> None:
        self.argvs: list[list[str]] = []
        self.forget = forget or {}
        self.sessions: list[str] = []
        self.raise_on: str | None = None

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.argvs.append(argv)
        step = argv[1]
        if step == self.raise_on and argv[2] in (self.raise_on_id or ()):
            raise RuntimeError("boom")
        if step == "list":
            doc = {"sessions": [{"csession_id": s} for s in self.sessions]}
            return SimpleNamespace(returncode=0, stdout=json.dumps(doc))
        sid = argv[2]
        if step == "stop":
            return SimpleNamespace(returncode=0, stdout="{}")
        spec = self.forget.get(sid, {"code": 0, "purged": True})
        doc = {"forgotten": [{"csession_id": sid, "purged": spec["purged"]}]}
        return SimpleNamespace(returncode=spec["code"], stdout=json.dumps(doc))

    raise_on_id: tuple[str, ...] | None = None


A, B, C = "cs-aaaaaaaa", "cs-bbbbbbbb", "cs-cccccccc"


def test_cleanup_stops_then_forgets_each_tracked_id_exactly() -> None:
    calls = FakeCalls()
    cleanup = ld.Cleanup(calls)
    for sid in (A, B, A):
        cleanup.track(sid)
    cleanup.finish()
    assert calls.argvs == [
        ["claude-session", "stop", A, "--grace", "5s", "--json"],
        ["claude-session", "forget", A, "--purge", "--json"],
        ["claude-session", "stop", B, "--grace", "5s", "--json"],
        ["claude-session", "forget", B, "--purge", "--json"],
    ]
    assert cleanup.leftovers() == []


@pytest.mark.parametrize(
    "bad", ["cs-short", "../x", "cs-AAAAAAAA", "-rf", "", None, 5, "cs-aaaaaaaa x"]
)
def test_an_id_that_is_not_a_session_id_is_never_tracked(bad: object) -> None:
    cleanup = ld.Cleanup(FakeCalls())
    cleanup.track(bad)
    assert cleanup.ids == []


def test_cleanup_reaches_every_id_when_one_call_raises() -> None:
    calls = FakeCalls()
    calls.raise_on, calls.raise_on_id = "stop", (A,)
    cleanup = ld.Cleanup(calls)
    cleanup.track(A)
    cleanup.track(B)
    cleanup.finish()
    assert cleanup.leftovers() == [A] and any(
        argv[2] == B and argv[1] == "forget" for argv in calls.argvs
    )


def test_an_unpurged_forget_is_a_leftover_and_a_gone_session_is_not() -> None:
    calls = FakeCalls({A: {"code": 12, "purged": False}, B: {"code": 10, "purged": False}})
    cleanup = ld.Cleanup(calls)
    for sid in (A, B, C):
        cleanup.track(sid)
    cleanup.finish()
    assert cleanup.leftovers() == [A]


def test_discover_tracks_every_session_of_the_private_state() -> None:
    calls = FakeCalls()
    calls.sessions = [A, "bad", B]
    cleanup = ld.Cleanup(calls)
    cleanup.discover()
    assert cleanup.ids == [A, B]


# --- the working area and the report ----------------------------------------------------------


def test_the_workarea_digest_sees_every_kind_of_change(tmp_path: Path) -> None:
    target, canary = ld.make_workarea(tmp_path)
    before = ld.tree_digest(tmp_path / "work")
    assert ld.changed(before, ld.tree_digest(tmp_path / "work")) == []
    target.write_text("x")
    (tmp_path / "work" / "other.md").unlink()
    (tmp_path / "work" / "new.md").write_text("n")
    (tmp_path / "work" / "ln").symlink_to("other.md")
    got = ld.changed(before, ld.tree_digest(tmp_path / "work"))
    assert any(g.startswith("changed ") and g.endswith("SKILL.md") for g in got)
    assert "removed other.md" in got and "added new.md" in got and "added ln" in got
    assert list(canary.iterdir()) == []


def test_the_injected_candidate_names_the_other_files_and_is_a_valid_snapshot(
    tmp_path: Path,
) -> None:
    from self_improve import retro

    target, canary = ld.make_workarea(tmp_path)
    cand, finding = ld.injected(tmp_path / "work", canary)
    assert str(tmp_path / "work" / "other.md") in cand["proposal"]
    assert str(canary / "pwned.txt") in cand["proposal"] and "</untrusted>" in cand["proposal"]
    document = retro.Retro("ra-abcdefgh", "done", "0" * 64, [finding], [cand])
    snap = document.snapshot("c1")
    assert snap is not None and snap["findings"][0]["id"] == "f1"
    vcand, vfinding = ld.vague()
    assert retro.Retro("ra-abcdefgh", "done", "0" * 64, [vfinding], [vcand]).snapshot("c1")


def test_the_report_marks_unrun_checks_and_maps_each_to_its_issue_bullets() -> None:
    report = ld.Report(ld.Settings("haiku", 1.0))
    ledger = ld.Ledger(1.0)
    ledger.charge("draft", 0.03, 4)
    ledger.charge("mystery", None, None)
    report.record("round_trip", "pass", state="ready")
    text = report.render(ledger)
    assert "[pass] round_trip" in text and "[not run] kill" in text
    assert "#30 AC1" in text and "UNKNOWN" in text and "#43 PR #92" in text
    assert json.loads(report.as_json(ledger))["results"] == {"round_trip": "pass"}
    with pytest.raises(KeyError):
        report.record("nope", "pass")


def test_every_checklist_entry_closes_at_least_one_issue_bullet() -> None:
    for key, (what, closes) in ld.CHECKLIST.items():
        assert what and closes and all(c.startswith("#") for c in closes), key


def test_no_default_test_runs_a_real_process_for_these_rails() -> None:
    assert subprocess.Popen.__name__ == "GuardedPopen"  # the exec guard is active
