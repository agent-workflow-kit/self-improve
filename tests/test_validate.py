"""``validate`` offline: every check, the warnings, the exit codes and the document shape.

Siblings and ``crontab`` are the fakes in ``tests/fakebin``; the real ones are never run.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from self_improve import cli, draft, gateway, retro, store, validatechecks

from .fakecron import FakeCrontab
from .fakes import FakeScript
from .schemacheck import assert_valid
from .test_store import V2


@pytest.fixture(autouse=True)
def private_home(isolated_environment: Path) -> None:
    for directory in (isolated_environment, isolated_environment / ".config"):
        directory.chmod(0o755)


@pytest.fixture
def crontab(isolated_environment: Path, fakebin: Path) -> FakeCrontab:
    return FakeCrontab(isolated_environment / ".fake-crontab")


@pytest.fixture
def good(fake_script: FakeScript, crontab: FakeCrontab) -> FakeScript:
    return fake_script


def write_config(home: Path, text: str, mode: int = 0o600) -> Path:
    directory = home / ".config" / "self-improve"
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o755)
    path = directory / "config.yaml"
    path.write_text(text)
    path.chmod(mode)
    return path


def validate(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(["validate", "--json", *argv])
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert_valid(doc, "cli/validate.json")
    return code, doc


def by_name(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in doc["checks"]}


# --- a good setup ---------------------------------------------------------------------------------


def test_good_setup_passes_with_the_offline_checks_only(
    good: FakeScript, capsys: pytest.CaptureFixture[str], golden
) -> None:  # noqa: ANN001
    code, doc = validate(capsys)
    assert code == 0
    assert doc["ok"] is True and "error" not in doc
    assert [c["name"] for c in doc["checks"]] == [
        "config", "config_safety", "state_dir", "claude_session", "session_audit",
        "plugin", "profile", "skill_preflight", "crontab", "env_file",
    ]  # fmt: skip
    assert all(c["ok"] and c["reason"] is None for c in doc["checks"])
    assert doc["warnings"] == []
    assert doc["unicode_version"] == unicodedata.unidata_version
    assert doc["pinned"] == {"claude_session": "0.45.2", "session_audit": "0.30.0"}
    golden.check_json("validate_good.json", {**doc, "unicode_version": "<unicode>"})


def test_pinned_values_come_from_the_constants(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retro, "MIN_VERSION", (0, 31, 7))
    monkeypatch.setattr(draft, "MIN_VERSION", (0, 50, 1))
    _, doc = validate(capsys)
    assert doc["pinned"] == {"claude_session": "0.50.1", "session_audit": "0.31.7"}


def test_validate_writes_nothing(
    good: FakeScript,
    crontab: FakeCrontab,
    isolated_environment: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def tree() -> list[Path]:  # the fake's own call log is not the tool's doing
        return sorted(
            p.relative_to(isolated_environment)
            for p in isolated_environment.rglob("*")
            if ".fake-crontab" not in p.parts
        )

    before = tree()
    validate(capsys)
    after = tree()
    assert after == before
    assert not (isolated_environment / ".local/state/self-improve").exists()
    assert crontab.writes() == 0


def test_only_version_calls_reach_the_siblings(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    validate(capsys)
    assert [c["step"] for c in good.calls()] == ["version", "version"]


def test_text_output(good: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "ok   config\n" in out and "pinned claude-session 0.45.2" in out


# --- missing or old siblings ---------------------------------------------------------------------


def test_old_siblings_fail_their_checks_and_hide_nothing(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.script("claude-session", "version", {"raw": "claude-session 0.45.1"})
    good.script("session-audit", "version", {"raw": "session-audit 0.29.0"})
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12 and doc["ok"] is False
    assert checks["claude_session"] == {
        "name": "claude_session", "ok": False, "reason": "claude_session_too_old",
    }  # fmt: skip
    assert checks["session_audit"]["reason"] == "session_audit_too_old"
    assert checks["config"]["ok"] and checks["plugin"]["ok"] and checks["crontab"]["ok"]
    assert doc["error"]["code"] == "failed"


def test_a_failing_version_call_is_a_failed_check(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.fail("session-audit", "version", code=2)
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["session_audit"]["reason"] == "session_audit_error"


# --- config ---------------------------------------------------------------------------------------


def test_invalid_config_is_exit_2_and_other_checks_still_run(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(isolated_environment, "draft:\n  max_turns: nope\n")
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 2
    assert doc["error"]["code"] == "config_invalid"
    assert checks["config"]["ok"] is False and checks["config"]["reason"] == "config_invalid"
    assert checks["claude_session"]["ok"] and checks["session_audit"]["ok"]
    assert checks["config_safety"]["ok"] is True
    assert checks["plugin"]["reason"] == "config_invalid"


@pytest.mark.parametrize(
    "tool", ["Agent", "Task", "WebFetch", "WebSearch", "NotebookEdit", "mcp__x"]
)
def test_draft_tools_the_profile_denies_are_config_invalid(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str], tool: str
) -> None:
    write_config(isolated_environment, f"draft:\n  tools: [Read, {tool}]\n")
    code, doc = validate(capsys)
    assert code == 2 and by_name(doc)["config"]["reason"] == "config_invalid"
    assert "draft.tools" in doc["error"]["message"]


def test_tools_the_custom_profile_denies_are_refused_with_their_aliases(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = isolated_environment / "p.yaml"
    profile.write_text("permissions:\n  deny: [Grep, 'Bash(rm:*)']\n")
    profile.chmod(0o600)
    write_config(
        isolated_environment, f"draft:\n  permission_profile: {profile}\n  tools: [Read, Grep]\n"
    )
    code, doc = validate(capsys)
    assert code == 2 and doc["error"]["code"] == "config_invalid"
    # Bash(...) is a rule, not a bare tool name: Bash itself stays usable.
    write_config(
        isolated_environment, f"draft:\n  permission_profile: {profile}\n  tools: [Read, Bash]\n"
    )
    code, _ = validate(capsys)
    assert code == 0


def test_denied_tools_helper() -> None:
    assert draft.denied_tools(["Read", "Task"], ["Task"]) == ["Task"]
    assert draft.denied_tools(["Read", "Agent"], ["Task"]) == ["Agent"]
    assert draft.denied_tools(["Read", "Bash"], ["Bash(x:*)"]) == []
    assert draft.denied_tools(["Read", "Write", "MultiEdit"], ["Edit"]) == ["Write", "MultiEdit"]
    assert draft.denied_tools(["Read", "WebFetch", "mcp__a"], ["Web*", "mcp__*"]) == [
        "WebFetch",
        "mcp__a",
    ]


def custom_profile(home: Path, deny: str, tools: str) -> None:
    profile = home / "p.yaml"
    profile.write_text(f"permissions:\n  deny: {deny}\n")
    profile.chmod(0o600)
    write_config(home, f"draft:\n  permission_profile: {profile}\n  tools: {tools}\n")


@pytest.mark.parametrize(
    ("deny", "tools"),
    [
        ("[Edit]", "[Read, Write]"),
        ("[Edit]", "[Read, MultiEdit]"),
        ("['Web*']", "[Read, WebFetch]"),
    ],
)
def test_profile_deny_aliases_and_wildcards_are_refused(
    good: FakeScript,
    isolated_environment: Path,
    capsys: pytest.CaptureFixture[str],
    deny: str,
    tools: str,
) -> None:
    custom_profile(isolated_environment, deny, tools)
    code, doc = validate(capsys)
    assert code == 2 and "draft.tools" in doc["error"]["message"]


@pytest.mark.parametrize("deny", ["5", "W", "{W: 1}", "null"])
def test_a_deny_that_is_not_a_list_names_no_tool(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str], deny: str
) -> None:
    custom_profile(isolated_environment, deny, "[Read, W]")
    code, doc = validate(capsys)
    assert code == 0 and by_name(doc)["config"]["ok"] is True


def test_config_flag_reads_that_file(
    good: FakeScript, isolated_environment: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = isolated_environment / "other.yaml"
    other.write_text("draft:\n  sandbox: preferred\n")
    other.chmod(0o600)
    code, doc = validate(capsys, "--config", str(other))
    assert code == 0 and doc["warnings"] == ["sandbox_lowered"]


# --- config_safety --------------------------------------------------------------------------------


def test_unsafe_config_is_a_failed_check_not_a_warning(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str], golden
) -> None:  # noqa: ANN001
    write_config(isolated_environment, "me:\n  name: x\n", mode=0o664)
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12 and doc["ok"] is False
    assert checks["config_safety"] == {
        "name": "config_safety", "ok": False, "reason": "group_writable",
    }  # fmt: skip
    assert checks["config"]["ok"] is True  # the unsafe file is skipped, the defaults stand in
    assert doc["error"]["code"] == "failed"
    assert "config_unsafe" not in doc["warnings"]
    shown = {**doc, "unicode_version": "<unicode>"}
    shown["error"] = {
        **doc["error"],
        "message": doc["error"]["message"].replace(str(isolated_environment), "<home>"),
    }
    golden.check_json("validate_unsafe_config.json", shown)


def test_unsafe_path_text_is_escaped(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    drop = isolated_environment / ".config" / "self-improve" / "config.d"
    write_config(isolated_environment, "me:\n  name: x\n")
    drop.mkdir()
    drop.chmod(0o755)
    evil = drop / "a\x1b[31m\nb.yaml"
    evil.write_text("me:\n  name: y\n")
    evil.chmod(0o666)
    code, doc = validate(capsys)
    assert code == 12
    message = doc["error"]["message"]
    assert "\x1b" not in message and "\n" not in message and message.isascii()


def test_unsafe_and_invalid_reports_exit_2_with_both_checks_failed(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(isolated_environment, "me:\n  name: x\n", mode=0o664)
    drop = isolated_environment / ".config" / "self-improve" / "config.d"
    drop.mkdir()
    drop.chmod(0o755)
    bad = drop / "10.yaml"
    bad.write_text("draft:\n  max_turns: nope\n")
    bad.chmod(0o600)
    code = cli.main(["validate", "--json"])
    out = capsys.readouterr().out
    assert code == 2, f"exit {code} (a signal exit shows 129/130/143); stdout={out!r}"
    doc = json.loads(out)
    assert_valid(doc, "cli/validate.json")
    checks = by_name(doc)
    assert checks["config"]["ok"] is False and checks["config_safety"]["ok"] is False


# --- state_dir ------------------------------------------------------------------------------------


def test_newer_database_is_reported_and_still_validates(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with store.open_store(migrations=V2):
        pass
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12 and checks["state_dir"] == {
        "name": "state_dir", "ok": False, "reason": "store_newer",
    }  # fmt: skip
    assert checks["config"]["ok"] and checks["claude_session"]["ok"]


def test_unsafe_state_directory_fails_state_dir(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with store.open_store():
        pass
    (isolated_environment / ".local/state/self-improve").chmod(0o755)
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["state_dir"]["reason"] == "state_unsafe"


def test_existing_database_is_not_modified(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with store.open_store():
        pass
    db = isolated_environment / ".local/state/self-improve/state.db"
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    code, _ = validate(capsys)
    assert code == 0 and (db.read_bytes(), db.stat().st_mtime_ns) == before


def test_pending_apply_recovery_warns(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with store.open_store():
        pass
    db = isolated_environment / ".local/state/self-improve/state.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
        " created_at) VALUES ('a', 'p', 'accept', '/x', 0, 't')"
    )
    conn.commit()
    conn.close()
    code, doc = validate(capsys)
    assert code == 0 and doc["warnings"] == ["recovery_pending"]


# --- plugin, profile, skill_preflight -------------------------------------------------------------


def test_unsafe_plugin_dir_fails_plugin_and_skill_preflight(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = isolated_environment / "plug"
    plugin.mkdir()
    plugin.chmod(0o777)
    write_config(isolated_environment, f"draft:\n  plugin_dirs: ['{plugin}']\n")
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12
    assert checks["plugin"]["reason"] == "unsafe_plugin_dir"
    assert checks["skill_preflight"]["reason"] == "unsafe_plugin_dir"
    assert checks["profile"]["ok"]


def test_missing_skill_fails_skill_preflight_only(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(isolated_environment, "draft:\n  skill: self-improve:nothing\n  skill_marker: m\n")
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12 and checks["skill_preflight"]["reason"] == "skill_not_found"
    assert checks["plugin"]["ok"] and checks["profile"]["ok"]


def test_group_writable_profile_fails_profile(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = isolated_environment / "p.yaml"
    profile.write_text("permissions:\n  deny: []\n")
    profile.chmod(0o664)
    write_config(isolated_environment, f"draft:\n  permission_profile: {profile}\n")
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["profile"]["reason"] == "profile_unsafe"


def test_missing_profile_fails_profile(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(
        isolated_environment, f"draft:\n  permission_profile: {isolated_environment}/nope.yaml\n"
    )
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["profile"]["reason"] == "profile_unsafe"


# --- sandbox_lowered ------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["preferred", '"off"'])
def test_lowered_sandbox_warns_and_exits_0(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    write_config(isolated_environment, f"draft:\n  sandbox: {value}\n")
    code, doc = validate(capsys)
    assert code == 0 and doc["ok"] is True and doc["warnings"] == ["sandbox_lowered"]


# --- crontab and env_file -------------------------------------------------------------------------


def install(capsys: pytest.CaptureFixture[str], *extra: str) -> None:
    assert cli.main(["cron", "install", *extra]) == 0
    capsys.readouterr()


def make_env_file(home: Path, mode: int = 0o600) -> Path:
    path = home / "cron.env"
    path.write_text("export A=1\n")
    path.chmod(mode)
    return path


def test_installed_block_with_safe_env_file_is_clean(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = make_env_file(isolated_environment)
    install(capsys, "--env-file", str(env))
    code, doc = validate(capsys)
    assert code == 0 and doc["warnings"] == []
    assert by_name(doc)["env_file"] == {"name": "env_file", "ok": True, "reason": None}


def test_env_file_made_unsafe_after_install_warns(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = make_env_file(isolated_environment)
    install(capsys, "--env-file", str(env))
    env.chmod(0o666)
    code, doc = validate(capsys)
    assert code == 0 and doc["ok"] is True and doc["warnings"] == ["env_file_unsafe"]
    assert by_name(doc)["env_file"]["reason"] == "group_writable"


def test_env_file_with_a_hostile_name_is_read_back(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = isolated_environment / "it's $x `y` & z.env"
    env.write_text("")
    env.chmod(0o600)
    install(capsys, "--env-file", str(env))
    env.chmod(0o660)
    _, doc = validate(capsys)
    assert doc["warnings"] == ["env_file_unsafe"]


def test_env_file_removed_after_install_warns(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = make_env_file(isolated_environment)
    install(capsys, "--env-file", str(env))
    env.unlink()
    _, doc = validate(capsys)
    assert doc["warnings"] == ["env_file_unsafe"]
    assert by_name(doc)["env_file"]["reason"] == "missing"


def test_scan_line_without_enable_warns_until_enabled(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, "--scan-every", "1h")
    code, doc = validate(capsys)
    assert code == 0 and doc["warnings"] == ["scan_line_without_enable"]
    write_config(isolated_environment, "scan:\n  enabled: true\n")
    _, doc = validate(capsys)
    assert doc["warnings"] == []


def test_prune_only_block_does_not_warn(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys)
    _, doc = validate(capsys)
    assert doc["warnings"] == []


def test_malformed_block_fails_crontab_and_skips_nothing_else(
    good: FakeScript, crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put("# self-improve managed end\n# self-improve managed\n")
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12 and checks["crontab"]["reason"] == "cron_block_malformed"
    assert checks["env_file"]["reason"] == "cron_block_malformed"
    assert checks["config"]["ok"]


def test_unreadable_crontab_fails_crontab(
    good: FakeScript, crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.script("list", {"exit": 2, "stderr": "boom"})
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["crontab"]["reason"] == "crontab_unavailable"


def test_hand_edited_block_is_reported_not_crashed(
    good: FakeScript, crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put(
        "# self-improve managed\n* * * * * echo 'unterminated\n# self-improve managed end\n"
    )
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["crontab"]["reason"] == "block_unreadable"


# --- independence ---------------------------------------------------------------------------------


def test_an_unexpected_exception_is_a_check_error_and_hides_nothing(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_ctx: validatechecks.Context) -> None:
        raise RuntimeError("secret text from somewhere")

    monkeypatch.setitem(validatechecks._CHECKS, "plugin", boom)
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12 and checks["plugin"]["reason"] == "check_error"
    assert "secret" not in json.dumps(doc)
    assert checks["profile"]["ok"] and checks["skill_preflight"]["ok"]


def test_registry_refuses_unknown_and_duplicate_checks() -> None:
    with pytest.raises(ValueError):
        validatechecks.check("nope")(lambda _c: None)
    with pytest.raises(ValueError):
        validatechecks.check("config")(lambda _c: None)


def test_config_with_probe_is_still_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate", "--probe", "--config", "/x/c.yaml"]) == 2


# --- review round 1 ---------------------------------------------------------------------------


def test_probe_only_checks_without_a_registration_fail(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("launch_plan", "retro_list"):
        monkeypatch.delitem(validatechecks._CHECKS, name)
    code, doc = validate(capsys, "--probe")
    checks = by_name(doc)
    assert code == 12
    for name in ("launch_plan", "retro_list"):
        assert checks[name]["ok"] is False and checks[name]["reason"] == "check_error"


def test_an_unregistered_offline_check_is_a_failure_not_a_skip(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(validatechecks._CHECKS, "session_audit")
    code, doc = validate(capsys)
    assert code == 12 and by_name(doc)["session_audit"]["reason"] == "check_error"


def test_missing_siblings_and_crontab(
    isolated_environment: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    golden,  # noqa: ANN001
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    # gateway.CRONTAB_PROGRAM is an absolute path the exec guard refuses to run, so the missing
    # binary is simulated at the gateway call: exactly what an OSError from Popen becomes.
    monkeypatch.setattr(
        gateway,
        "crontab_read",
        lambda: gateway.CrontabResult(None, b"", b"", error="FileNotFoundError"),
    )
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 12
    assert checks["claude_session"]["reason"] == "claude_session_missing"
    assert checks["session_audit"]["reason"] == "session_audit_missing"
    assert checks["crontab"]["reason"] == "crontab_unavailable"
    assert checks["env_file"]["reason"] == "crontab_unavailable"
    assert doc["error"]["code"] == "failed"
    golden.check_json("validate_missing_siblings.json", {**doc, "unicode_version": "<unicode>"})


def test_a_non_cli_error_in_config_is_exit_2_config_invalid(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_kw: Any) -> None:
        raise OSError("disk on fire")

    monkeypatch.setattr("self_improve.config.load", boom)
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 2 and doc["error"]["code"] == "config_invalid"
    assert checks["config"]["reason"] == "config_invalid"
    assert "fire" not in json.dumps(doc)
    assert checks["claude_session"]["ok"]


def test_a_crash_inside_the_config_check_is_still_config_invalid(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_ctx: validatechecks.Context) -> None:
        raise RuntimeError("x")

    monkeypatch.setitem(validatechecks._CHECKS, "config", boom)
    code, doc = validate(capsys)
    assert code == 2 and doc["error"]["code"] == "config_invalid"


def hostile_dropin(home: Path, name: str) -> Path:
    drop = home / ".config" / "self-improve" / "config.d"
    drop.mkdir(parents=True, exist_ok=True)
    drop.chmod(0o755)
    evil = drop / name
    evil.write_text("me:\n  name: y\n")
    evil.chmod(0o666)
    return evil


def test_hostile_name_is_escaped_exactly_once(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(isolated_environment, "me:\n  name: x\n")
    hostile_dropin(isolated_environment, "a\nb\\c.yaml")
    _, doc = validate(capsys)
    message = doc["error"]["message"]
    assert "config.d/a\\x0ab\\\\c.yaml" in message
    assert "\\\\x0a" not in message


def test_a_long_hostile_name_is_cut_between_escape_tokens(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(isolated_environment, "me:\n  name: x\n")
    hostile_dropin(isolated_environment, "\n" * 200 + ".yaml")
    _, doc = validate(capsys)
    message = doc["error"]["message"]
    assert len(message) <= 2048 and message.isascii()
    assert re.search(r"(\\x0a)+\\<cut: \d+ more characters>", message)


def test_unsafe_config_keeps_its_word_when_another_file_fails_to_load(
    good: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(isolated_environment, "me:\n  name: x\n", mode=0o660)
    drop = isolated_environment / ".config" / "self-improve" / "config.d"
    drop.mkdir()
    drop.chmod(0o755)
    (drop / "a.yaml").write_text("{{{ not yaml")
    (drop / "a.yaml").chmod(0o600)
    code, doc = validate(capsys)
    checks = by_name(doc)
    assert code == 2 and checks["config"]["ok"] is False
    assert checks["config_safety"]["reason"] == "group_writable"
