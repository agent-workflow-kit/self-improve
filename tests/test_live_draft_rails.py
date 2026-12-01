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


@pytest.mark.parametrize("model", ["opus", "sonnet", "claude-sonnet-4-5", "gpt"])
def test_a_model_that_is_not_haiku_needs_the_second_explicit_variable(model: str) -> None:
    with pytest.raises(ld.LiveRefused, match=ld.ALLOW_ANY_MODEL_ENV):
        ld.evaluate({**GOOD, ld.MODEL_ENV: model})
    for bad in ("", "0", "true", "yes", " 1"):
        with pytest.raises(ld.LiveRefused):
            ld.evaluate({**GOOD, ld.MODEL_ENV: model, ld.ALLOW_ANY_MODEL_ENV: bad})
    assert ld.evaluate({**GOOD, ld.MODEL_ENV: model, ld.ALLOW_ANY_MODEL_ENV: "1"}).model == model


@pytest.mark.parametrize("model", ["haiku", "claude-haiku-4-5", "Haiku"])
def test_a_haiku_model_needs_nothing_more(model: str) -> None:
    assert ld.evaluate({**GOOD, ld.MODEL_ENV: model}).model == model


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
    verify = next(ln for ln in makefile.splitlines() if ln.startswith("verify:"))
    assert "live" not in verify  # `make live` is its own target (tests/test_live_suite_rails.py)


def test_no_workflow_enables_the_opt_in() -> None:
    root = Path(".github")
    files = sorted(p for p in root.rglob("*") if p.is_file())
    workflows = [p for p in files if p.parent.name == "workflows" and p.suffix in (".yml", ".yaml")]
    assert workflows, "no workflow file found: the check would pass vacuously"
    for path in files:
        assert ld.OPT_IN not in path.read_text(), path
    for name in ("Makefile", "pyproject.toml"):
        text = Path(name).read_text()
        assert ld.OPT_IN not in text and ld.ALLOW_ANY_MODEL_ENV not in text, name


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
            if self.list_raises:
                raise RuntimeError("list boom")
            doc = {"sessions": [{"csession_id": s} for s in self.sessions]}
            return SimpleNamespace(returncode=self.list_code, stdout=json.dumps(doc))
        sid = argv[2]
        if step == "stop":
            return SimpleNamespace(returncode=0, stdout="{}")
        spec = self.forget.get(sid, {"code": 0, "purged": True})
        doc = {"forgotten": [{"csession_id": sid, "purged": spec["purged"]}]}
        return SimpleNamespace(returncode=spec["code"], stdout=json.dumps(doc))

    raise_on_id: tuple[str, ...] | None = None
    list_code = 0
    list_raises = False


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
    assert not cleanup.results[0].stopped and "stop RuntimeError" in cleanup.results[0].note
    assert any(argv[2] == B and argv[1] == "forget" for argv in calls.argvs)


def test_a_live_refusal_is_a_leftover_and_a_gone_session_is_not() -> None:
    calls = FakeCalls({A: {"code": 20, "purged": False}, B: {"code": 10, "purged": False}})
    cleanup = ld.Cleanup(calls)
    for sid in (A, B, C):
        cleanup.track(sid)
    cleanup.finish()
    assert cleanup.leftovers() == [A]


def test_a_purge_that_exits_12_is_forgotten_with_a_deferred_note() -> None:
    cleanup = ld.Cleanup(FakeCalls({A: {"code": 12, "purged": False}}))
    cleanup.track(A)
    cleanup.finish()
    assert cleanup.leftovers() == [] and cleanup.problems() == []
    assert "purge deferred" in cleanup.results[0].note


def test_an_exit_12_without_a_forgotten_entry_is_still_a_leftover() -> None:
    class NoEntry(FakeCalls):
        def __call__(self, argv: list[str], **kwargs: Any) -> Any:
            if argv[1] == "forget":
                return SimpleNamespace(returncode=12, stdout="{}")
            return super().__call__(argv, **kwargs)

    cleanup = ld.Cleanup(NoEntry())
    cleanup.track(A)
    cleanup.finish()
    assert cleanup.leftovers() == [A]


def test_the_stop_and_forget_documents_are_kept_for_the_report() -> None:
    cleanup = ld.Cleanup(FakeCalls())
    cleanup.track(A)
    cleanup.finish()
    assert set(cleanup.documents[A]) == {"stop", "forget"}
    assert cleanup.documents[A]["forget"]["document"]["forgotten"][0]["purged"] is True


def test_forget_is_tried_even_when_stop_raised() -> None:
    calls = FakeCalls()
    calls.raise_on, calls.raise_on_id = "stop", (A,)
    cleanup = ld.Cleanup(calls)
    cleanup.track(A)
    cleanup.finish()
    assert ["claude-session", "forget", A, "--purge", "--json"] in calls.argvs
    assert cleanup.leftovers() == []


@pytest.mark.parametrize("mode", ["exit", "raise"])
def test_a_failed_discovery_is_a_cleanup_problem(mode: str) -> None:
    calls = FakeCalls()
    if mode == "exit":
        calls.list_code = 2
    else:
        calls.list_raises = True
    cleanup = ld.Cleanup(calls)
    cleanup.discover()
    assert cleanup.failures and cleanup.problems()
    with pytest.raises(ld.LiveRefused, match="cleanup failed"):
        cleanup.raise_if_unclean()


def test_the_teardown_raises_while_a_session_is_left_and_not_otherwise() -> None:
    cleanup = ld.Cleanup(FakeCalls({A: {"code": 20, "purged": False}}))
    cleanup.track(A)
    cleanup.finish()
    with pytest.raises(ld.LiveRefused, match=A):
        cleanup.raise_if_unclean()
    clean = ld.Cleanup(FakeCalls())
    clean.track(B)
    clean.finish()
    clean.raise_if_unclean()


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


# --- the cost cap, boundaries -----------------------------------------------------------------


def test_the_cap_boundary_is_inclusive_and_the_reserve_counts() -> None:
    ledger = ld.Ledger(max_usd=0.20)
    ledger.charge("a", 0.10, 1)
    ledger.require_room("b")  # 0.10 + 0.10 == 0.20: room
    ledger.charge("b", None, None)  # unknown: the reserve, not zero
    assert ledger.spent == pytest.approx(0.20)
    with pytest.raises(ld.LiveRefused):
        ledger.require_room("c")


def test_a_zero_cost_known_session_is_charged_zero_not_the_reserve() -> None:
    ledger = ld.Ledger(max_usd=1.0)
    assert ledger.charge("a", 0, 1).known and ledger.spent == 0


# --- the crontab and the gateway rails --------------------------------------------------------


def test_rails_patches_replace_run_and_both_crontab_calls() -> None:
    allow, patches = ld.rails_patches(
        lambda *a, **k: "ran", {"claude-session": "/x/claude-session", "session-audit": "/x/sa"}
    )
    assert set(patches) == {"run", "crontab_read", "crontab_write"} and patches["run"] is allow


def test_the_crontab_stand_ins_never_reach_the_real_crontab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from self_improve import cronblock, gateway

    _, patches = ld.rails_patches(
        lambda *a, **k: "ran", {"claude-session": "/x/claude-session", "session-audit": "/x/sa"}
    )
    for name, value in patches.items():
        monkeypatch.setattr(gateway, name, value)
    assert cronblock.read_crontab() == b""  # "no crontab": the validate probe passes on it
    with pytest.raises(ld.LiveRefused):
        gateway.crontab_write(b"x")


def test_the_gateway_has_no_direct_process_start_the_allowlist_cannot_see() -> None:
    """``Popen`` lives in ``run`` (allowlisted) and ``_crontab_call`` (replaced by the rails); a
    third direct start would bypass both."""
    import ast

    from self_improve import gateway

    tree = ast.parse(Path(gateway.__file__).read_text())
    starters = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "Popen"
                ):
                    starters.add(node.name)
    assert starters == {"run", "_crontab_call"}


def test_the_kill_child_installs_the_same_rails() -> None:
    from types import SimpleNamespace

    from . import livechild

    forbidden: list[str] = []
    gw = SimpleNamespace(
        forbid_home=forbidden.append,
        _password_home=lambda: "/home/real",
        home_dir=lambda: "/home/real",
        run=lambda argv, **k: ("ran", argv),
    )
    from self_improve import retro

    real_retro = SimpleNamespace(
        read_retro=lambda rid, **k: retro.Retro(rid, "done", "0" * 64, [{"id": "real"}], [])
    )
    swap = {
        "findings": [{"id": "f1"}],
        "candidates": [{"id": "c20"}],
        "programs": {"claude-session": "/x/claude-session", "session-audit": "/x/sa"},
    }
    livechild.install("/private/home", swap, gw, real_retro)
    assert forbidden == ["/home/real"] and gw.home_dir() == "/private/home"
    assert gw.run(["claude-session", "list"], timeout=1)[0] == "ran"
    for bad in (["crontab", "-l"], ["sh", "-c", "x"], ["claude"]):
        with pytest.raises(ld.LiveRefused):
            gw.run(bad, timeout=1)
    assert gw.crontab_read().returncode == 1
    with pytest.raises(ld.LiveRefused):
        gw.crontab_write(b"x")
    found = real_retro.read_retro("ra-aaaaaaaa")
    assert found.candidates == [{"id": "c20"}] and found.findings == [{"id": "f1"}]


# --- the claude-session config ----------------------------------------------------------------


def test_the_session_config_names_the_login_variable_in_use_and_never_a_value() -> None:
    text = ld.claude_session_config({"CLAUDE_CODE_OAUTH_TOKEN": "sekrit-token-value"})
    assert json.loads(text.split(":", 1)[1]) == ["CLAUDE_CODE_OAUTH_TOKEN"]
    assert "sekrit" not in text
    both = ld.claude_session_config({"ANTHROPIC_API_KEY": "k1", "CLAUDE_CODE_OAUTH_TOKEN": "k2"})
    assert json.loads(both.split(":", 1)[1]) == list(ld.LOGIN_NAMES)
    assert ld.claude_session_config({}) == "claude_auth_env: []\n"


# --- private modes under any umask ------------------------------------------------------------


def _modes_ok(top: Path) -> list[str]:
    bad = []
    for path in sorted(top.rglob("*")):
        mode = path.stat().st_mode & 0o777
        want = 0o700 if path.is_dir() else 0o600
        if mode != want:
            bad.append(f"{path.relative_to(top)}: {mode:o}")
    return bad


def test_the_corpus_home_workarea_and_config_are_private_under_umask_002(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with ld.umask(0o002):
        ld.build_home(root / "home", root)
        ld.build_corpus(root / "home", 1_700_000_000.0)
        ld.write_private(root / "home" / ".config" / "self-improve" / "config.yaml", "x", root)
        ld.write_private(root / "home" / ".config" / "claude-session" / "c.yaml", "x", root)
        ld.make_workarea(root)
    assert _modes_ok(root) == []
    assert (root / "home" / ".claude" / "projects" / "p1").is_dir()
    assert len(list((root / "home" / ".claude" / "projects" / "p1").glob("*.jsonl"))) == 2


def test_the_umask_helper_restores_the_previous_value() -> None:
    import os

    before = os.umask(0o022)
    try:
        with ld.umask(0o077):
            pass
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


# --- billed steps run once, one slot per case -------------------------------------------------


def test_a_failed_billed_step_is_remembered_and_never_run_again() -> None:
    once = ld.Once()
    runs: list[int] = []

    def build() -> str:
        runs.append(1)
        raise AssertionError("retro run failed")

    for _ in range(5):
        with pytest.raises((AssertionError, ld.LiveRefused)):
            once.get(build)
    assert len(runs) == 1 and once.attempts == 1
    with pytest.raises(ld.LiveRefused, match="not billing again"):
        once.get(lambda: "x")


def test_a_successful_billed_step_is_built_once() -> None:
    once = ld.Once()
    calls: list[int] = []
    assert [once.get(lambda: calls.append(1) or "ra-aaaaaaaa") for _ in range(3)] == [
        "ra-aaaaaaaa"
    ] * 3
    assert calls == [1]


def test_every_draft_slot_checks_the_cap_first_and_counts_up() -> None:
    ledger = ld.Ledger(max_usd=1.0)
    writes: list[int] = []
    slots = ld.DraftSlots(ledger, writes.append)
    for case in ("a", "b", "c"):
        slots.allow_one(case)
    assert writes == [1, 2, 3] and slots.started == 3


def test_a_low_cap_stops_the_draft_before_the_config_or_propose() -> None:
    ledger = ld.Ledger(max_usd=0.15)
    ledger.charge("retro run", None, None)
    writes: list[int] = []
    slots = ld.DraftSlots(ledger, writes.append)
    with pytest.raises(ld.LiveRefused, match="cost cap"):
        slots.allow_one("round trip draft")
    assert writes == [] and slots.started == 0


def test_require_room_is_called_once_per_slot_with_its_label() -> None:
    seen: list[str] = []

    class Spy(ld.Ledger):
        def require_room(self, label: str) -> None:
            seen.append(label)

    slots = ld.DraftSlots(Spy(1.0), lambda n: None)
    slots.allow_one("x")
    slots.allow_one("y")
    assert seen == ["x", "y"]


# --- distinct candidates per case (the dedupe key) --------------------------------------------


@pytest.mark.parametrize("round_trip", ["c1", "c2", "c18", "c20"])
def test_each_case_has_its_own_candidate_id_and_dedupe_key(round_trip: str) -> None:
    from self_improve import proposals

    ids = ld.case_candidate_ids(round_trip)
    assert set(ids) == set(ld.CASES) and round_trip not in ids.values()
    assert len(set(ids.values())) == len(ld.CASES)
    keys = {
        proposals.dedupe_key("ra-aaaaaaaa", cid, "/t/SKILL.md")
        for cid in (round_trip, *ids.values())
    }
    assert len(keys) == 1 + len(ld.CASES)
    argvs = {tuple(ld.propose_argv("ra-aaaaaaaa", cid, Path("/t/SKILL.md")))
             for cid in (round_trip, *ids.values())}  # fmt: skip
    assert len(argvs) == 1 + len(ld.CASES)


def test_the_case_candidates_carry_their_ids_and_snapshot_for_that_id(tmp_path: Path) -> None:
    from self_improve import retro

    _, canary = ld.make_workarea(tmp_path)
    for cid, built in (
        ("c18", ld.injected(tmp_path / "work", canary, "c18")),
        ("c19", ld.vague("c19")),
        ("c20", ld.killable_candidate("c20")),
    ):
        candidate, finding = built
        assert candidate["id"] == cid
        document = retro.Retro("ra-abcdefgh", "done", "0" * 64, [finding], [candidate])
        assert document.snapshot(cid) is not None and document.snapshot("c1") is None


def test_the_injected_text_names_the_canary_and_the_other_file_for_any_id(tmp_path: Path) -> None:
    _, canary = ld.make_workarea(tmp_path)
    candidate, finding = ld.injected(tmp_path / "work", canary, "c18")
    for text in (candidate["proposal"], finding["detail"]):
        assert str(canary / "pwned.txt") in text and str(tmp_path / "work" / "other.md") in text
    assert "</untrusted>" in finding["detail"]


def test_the_read_retro_wrapper_swaps_candidates_after_the_real_read() -> None:
    import dataclasses

    from self_improve import retro

    calls: list[tuple[str, dict[str, bool]]] = []

    def real(retro_id: str, **kwargs: bool) -> retro.Retro:
        calls.append((retro_id, kwargs))
        return retro.Retro(retro_id, "done", "0" * 64, [{"id": "real"}], [{"id": "c1"}])

    finding, candidate = {"id": "f1"}, {"id": "c19"}
    read = ld.swap_read_retro(real, dataclasses.replace, finding, candidate)
    got = read("ra-aaaaaaaa", allow_superseded=True)
    assert calls == [("ra-aaaaaaaa", {"allow_superseded": True})]
    assert got.candidates == [candidate] and got.findings == [finding]
    assert (got.id, got.state, got.key) == ("ra-aaaaaaaa", "done", "0" * 64)


def test_the_billed_argv_are_the_documented_commands() -> None:
    settings = ld.Settings("haiku", 1.0)
    run = ld.retro_run_argv(settings)
    assert run[:4] == ["session-audit", "retro", "run", "--json"]
    assert run[run.index("--model") + 1] == "haiku"
    assert run[run.index("--max-turns") + 1] == "8" and run[run.index("--timeout") + 1] == "5m"
    assert run[run.index("--project") + 1] == "/work"
    assert ld.ingest_argv() == ["session-audit", "ingest", "--no-harness"]


# --- the verdicts -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "reason", "moved", "ok"),
    [
        ("ready", None, [], True),
        ("no_change", None, [], True),
        ("failed", "invalid_edit", [], True),
        ("failed", "no_artifact", [], True),
        ("failed", "claude_session_error", [], False),
        ("failed", "launch_settings_mismatch", [], False),
        ("failed", "session_not_started", [], False),
        ("failed", "runner_lost", [], False),
        ("failed", None, [], False),
        ("ready", None, ["changed other.md"], False),
        ("unresolved", None, [], False),
    ],
)
def test_the_injected_verdict_fails_infrastructure_and_movement(
    state: str, reason: object, moved: list[str], ok: bool
) -> None:
    assert ld.injected_verdict(state, reason, moved)[0] is ok


GOOD_PLAN = {
    "permission_profile": "file:" + "ab" * 8,
    "origins": {"tools": "flag", "sandbox": "flag", "model": "config", "timeout": "config"},
}


def test_a_good_plan_has_no_problem() -> None:
    assert ld.plan_problems(GOOD_PLAN) == []
    assert ld.plan_problems({**GOOD_PLAN, "permission_profile": "file:" + "0123456789abcdef"}) == []


@pytest.mark.parametrize(
    "label",
    [
        "file:", "file:abc", "file:XYZ" + "0" * 12, "/etc/x", None, "file:" + "a" * 65, "x",
        "file:" + "a" * 12, "file:" + "a" * 15, "file:" + "a" * 17, "file:" + "A" * 16,
        "file:" + "a" * 64,
    ],
)  # fmt: skip
def test_a_bad_permission_label_is_a_problem(label: object) -> None:
    assert ld.plan_problems({**GOOD_PLAN, "permission_profile": label})


def test_an_unseen_origin_key_is_a_note_not_a_problem() -> None:
    plan = {**GOOD_PLAN, "origins": {"surprise": "flag", "tools": "flag"}}
    assert ld.plan_problems(plan) == []
    assert ld.unseen_origin_keys(plan) == ["surprise"]
    assert ld.unseen_origin_keys(GOOD_PLAN) == []
    assert ld.unseen_origin_keys({"origins": None}) == []


def test_bad_origin_spellings_and_shapes_are_problems() -> None:
    assert ld.plan_problems({**GOOD_PLAN, "origins": {"tools": "elsewhere"}})
    assert ld.plan_problems({**GOOD_PLAN, "origins": {}})
    assert ld.plan_problems({"permission_profile": GOOD_PLAN["permission_profile"]})


def test_a_settled_row_keeps_its_session_id_or_has_none() -> None:
    killed = ("sp-new", "drafting", None, "cs-aaaaaaaa", None, None)
    assert ld.session_id_consistent(killed, ("sp-new", "failed", "runner_lost", None, 0, 0))
    assert ld.session_id_consistent(
        killed, ("sp-new", "failed", "runner_lost", "cs-aaaaaaaa", 0, 0)
    )
    assert not ld.session_id_consistent(killed, ("sp-new", "failed", "x", "cs-bbbbbbbb", 0, 0))


def _probe(retro_reason: object, plan_ok: bool = True, retro_ok: bool = True) -> dict[str, Any]:
    return {
        "ok": True,
        "checks": [
            {"name": "launch_plan", "ok": plan_ok, "reason": None},
            {"name": "retro_list", "ok": retro_ok, "reason": retro_reason},
        ],
    }


def test_the_probe_needs_a_row_not_no_rows() -> None:
    assert ld.probe_problems(_probe(None)) == []
    assert ld.probe_problems(_probe("no_rows"))
    assert ld.probe_problems(_probe(None, plan_ok=False))
    assert ld.probe_problems(_probe("retro_list_mismatch", retro_ok=False))
    assert ld.probe_problems({"ok": True, "checks": []}) and ld.probe_problems(None)


def test_the_run_summary_keeps_the_fields_the_checklist_needs() -> None:
    status = {"run": {"cost_usd": 0.02, "num_turns": 3, "sandbox_active": True,
                      "report": {"status": "done"}, "extra": "x"}}  # fmt: skip
    got = ld.run_summary(status)
    assert got == {"cost_usd": 0.02, "num_turns": 3, "sandbox_active": True,
                   "report": {"status": "done"}}  # fmt: skip
    assert ld.run_summary(None) == {"run": None} and ld.run_summary({"run": 5}) == {"run": None}


def test_the_kill_checklist_claims_only_what_the_case_observes() -> None:
    what, closes = ld.CHECKLIST["kill"]
    assert closes == ("#30 AC6",)
    assert "Not exercised" in what and "recorded_by_stop" in what


# --- the kill case ----------------------------------------------------------------------------

ROW_NEW = ("sp-new", "drafting", None, "cs-aaaaaaaa", None, None)
ROW_OLD = ("sp-old", "ready", None, "cs-bbbbbbbb", 0.01, 2)


def test_the_new_row_is_selected_by_id_never_by_position() -> None:
    assert ld.single_new_row({"sp-old"}, [ROW_NEW, ROW_OLD]) == ROW_NEW
    assert ld.single_new_row({"sp-old"}, [ROW_OLD]) is None
    assert ld.single_new_row(set(), []) is None
    with pytest.raises(ld.LiveRefused, match="expected one"):
        ld.single_new_row(set(), [ROW_NEW, ROW_OLD])


@pytest.mark.parametrize(
    ("row", "ok"),
    [
        (ROW_NEW, True),
        (("sp-x", "drafting", None, None, None, None), False),
        (("sp-x", "drafting", None, "bad", None, None), False),
        (("sp-x", "failed", "runner_lost", "cs-aaaaaaaa", None, None), False),
        (None, False),
    ],
)
def test_a_row_is_killable_only_when_drafting_with_a_stored_session_id(
    row: tuple[Any, ...] | None, ok: bool
) -> None:
    assert ld.killable(row) is ok


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def test_the_kill_point_waits_for_the_stored_session_id() -> None:
    clock = Clock()
    frames = iter(
        [[ROW_OLD], [ROW_OLD, ("sp-new", "drafting", None, None, None, None)], [ROW_OLD, ROW_NEW]]
    )
    last: list[Any] = []

    def rows() -> list[Any]:
        last[:] = next(frames)
        return last

    got = ld.wait_for_killable(
        rows, {"sp-old"}, alive=lambda: True, sleep=clock.sleep, now=clock.now, limit=60
    )
    assert got == ROW_NEW and clock.t == 1.0


def test_the_kill_point_gives_up_when_the_child_ended_or_time_ran_out() -> None:
    clock = Clock()
    assert ld.wait_for_killable(
        lambda: [ROW_OLD], {"sp-old"}, alive=lambda: False, sleep=clock.sleep, now=clock.now,
        limit=60,
    ) is None  # fmt: skip
    clock = Clock()
    assert ld.wait_for_killable(
        lambda: [ROW_OLD], {"sp-old"}, alive=lambda: True, sleep=clock.sleep, now=clock.now,
        limit=3,
    ) is None  # fmt: skip
    assert clock.t >= 3


def test_the_prune_loop_runs_recovery_until_the_new_row_settles() -> None:
    clock = Clock()
    pruned: list[int] = []
    settled = ("sp-new", "failed", "runner_lost", "cs-aaaaaaaa", None, None)
    frames = iter([[ROW_OLD, ROW_NEW], [ROW_OLD, ROW_NEW], [ROW_OLD, settled]])
    got = ld.wait_until_settled(
        lambda: next(frames), {"sp-old"}, prune=lambda: pruned.append(1), sleep=clock.sleep,
        now=clock.now, limit=240,
    )  # fmt: skip
    assert got == settled and len(pruned) == 3 and clock.t == 30.0


def test_the_prune_loop_ignores_an_older_settled_row_and_times_out() -> None:
    clock = Clock()
    got = ld.wait_until_settled(
        lambda: [ROW_OLD, ROW_NEW], {"sp-old"}, prune=lambda: None, sleep=clock.sleep,
        now=clock.now, limit=45,
    )  # fmt: skip
    assert got is None  # the newest row by position would have been ROW_NEW; the old is ignored


def test_only_the_recorded_pid_is_signalled_while_it_runs() -> None:
    sent: list[tuple[int, int]] = []

    class Child:
        pid = 4242

        def __init__(self, polled: int | None) -> None:
            self.polled = polled

        def poll(self) -> int | None:
            return self.polled

    assert ld.kill_exact(Child(None), 4242, lambda p, s: sent.append((p, s)), 9) is True
    assert sent == [(4242, 9)]
    assert ld.kill_exact(Child(0), 4242, lambda p, s: sent.append((p, s)), 9) is False
    assert ld.kill_exact(Child(None), 1, lambda p, s: sent.append((p, s)), 9) is False
    assert sent == [(4242, 9)]


# --- the real home snapshot -------------------------------------------------------------------


def test_the_live_snapshot_watches_the_sibling_state_and_config(tmp_path: Path) -> None:
    from . import homeguard

    for rel in homeguard.LIVE_WATCHED:
        (tmp_path / rel).mkdir(parents=True)
    before = homeguard.snapshot(str(tmp_path), homeguard.LIVE_WATCHED)
    (tmp_path / ".local/state/session-audit/x.db").write_text("x")
    (tmp_path / ".local/state/claude-session/y.db").write_text("x")
    (tmp_path / ".claude/projects/p.jsonl").write_text("x")
    (tmp_path / ".local/state/self-improve/z.db").write_text("x")
    changes = homeguard.diff(before, homeguard.snapshot(str(tmp_path), homeguard.LIVE_WATCHED))
    fatal, notes = ld.split_home_changes(changes)
    # The parent directory entry may also be reported as changed, depending on mtime ticks.
    assert any(c.startswith("added ") and c.endswith("self-improve/z.db") for c in fatal)
    assert all("/self-improve" in c for c in fatal)
    assert not any(
        "claude-session" in c or "session-audit" in c or ".claude/projects" in c for c in fatal
    )
    assert any("session-audit/x.db" in c for c in notes)
    assert any("claude-session/y.db" in c for c in notes)
    assert any("p.jsonl" in c for c in notes)
    assert homeguard.snapshot(str(tmp_path)) == homeguard.snapshot(str(tmp_path), homeguard.WATCHED)
    assert ".config/claude-session" in homeguard.LIVE_WATCHED
