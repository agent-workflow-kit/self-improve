"""``cron install|uninstall``: block text, crontab handling, env file checks, failure modes.

Every crontab call goes to the fake in ``tests/fakebin``; the real one is never run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from self_improve import cli, cronblock, envfile, gateway
from self_improve.cronblock import END, START

from .execguard import RealExecRefused
from .fakecron import FakeCrontab
from .schemacheck import assert_valid

BLOCK_RE = re.compile(r"^# self-improve managed\n(.*\n)*# self-improve managed end\n$")


@pytest.fixture(autouse=True)
def private_home(isolated_environment: Path) -> None:
    """The config and env-file checks refuse group-writable directories; the umask may not."""
    for directory in (isolated_environment, isolated_environment / ".config"):
        directory.chmod(0o755)


@pytest.fixture
def crontab(isolated_environment: Path, fakebin: Path) -> FakeCrontab:
    return FakeCrontab(isolated_environment / ".fake-crontab")


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def make_block(**kw: object) -> str:
    args: dict[str, object] = {
        "user": "tester",
        "home": "/home/t",
        "path_env": "",
        "scan_every": None,
        "env_file": None,
    }
    args.update(kw)
    return cronblock.build_block(**args)  # type: ignore[arg-type]


def minute(user: str = "tester") -> int:
    return int(hashlib.sha256(user.encode()).hexdigest()[:8], 16) % 60


# --- the block text -----------------------------------------------------------------------------


def test_default_block_holds_only_the_daily_prune(golden) -> None:  # noqa: ANN001
    block = make_block(user="alice")
    assert BLOCK_RE.match(block)
    golden.check("cron_block_default.txt", block)


def test_block_with_scan_and_env_file(golden) -> None:  # noqa: ANN001
    block = make_block(user="alice", scan_every="30m", env_file="/home/t/.env sp")
    golden.check("cron_block_scan_env.txt", block)


def test_minute_is_the_hash_of_the_user_name() -> None:
    assert cronblock.minute_for("tester") == minute()
    assert f"{minute()} 3 * * * " in make_block()


@pytest.mark.parametrize(
    ("every", "fields"),
    [
        ("5", "{m5} * * * *"),
        ("5m", "{m5} * * * *"),
        ("30m", "{m30} * * * *"),
        ("60m", "{m} */1 * * *"),
        ("1h", "{m} */1 * * *"),
        ("6h", "{m} */6 * * *"),
        ("24h", "{m} 2 * * *"),
    ],
)
def test_scan_schedules(every: str, fields: str) -> None:
    m = minute()
    expected = fields.format(
        m=m,
        m5=",".join(str(x) for x in range(m % 5, 60, 5)),
        m30=",".join(str(x) for x in range(m % 30, 60, 30)),
    )
    assert cronblock.scan_schedule(every, m) == expected


def test_scan_line_comes_before_prune_and_both_use_the_actor() -> None:
    lines = make_block(scan_every="1h").splitlines()
    assert lines[0] == START and lines[-1] == END and len(lines) == 4
    assert "exec self-improve scan --quiet --actor auto:self-improve-cron" in lines[1]
    assert "exec self-improve prune --quiet --actor auto:self-improve-cron" in lines[2]


def test_path_is_home_tool_dirs_then_system(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("claude-session", "claude"):
        (tools / name).write_text("#!/bin/sh\n")
        (tools / name).chmod(0o755)
    path_env = os.pathsep.join(["relative", str(tools), "/nonexistent"])
    value = cronblock.path_value("/home/t", path_env)
    assert value == f"/home/t/.local/bin:{tools}:/usr/local/bin:/usr/bin:/bin"


def test_tool_dirs_ignore_non_executable_and_unsafe_names(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "claude").write_text("x")
    (plain / "claude").chmod(0o644)
    bad = tmp_path / "back\\slash"
    bad.mkdir()
    (bad / "claude-session").write_text("x")
    (bad / "claude-session").chmod(0o755)
    assert cronblock.tool_dirs(os.pathsep.join([str(plain), str(bad)])) == []


@pytest.mark.parametrize("home", ["relative", "/h/a:b", "/h/a\nb", "/h/a\\b", "/h/a\x00b"])
def test_an_unusable_home_is_refused(home: str) -> None:
    with pytest.raises(Exception, match="home directory"):
        cronblock.path_value(home, "")


HOSTILE = [
    "/home/t/a b",
    "/home/t/it's",
    "/home/t/$HOME",
    "/home/t/`id`",
    "/home/t/a;b",
    '/home/t/a"b',
    "/home/t/a&b|c>d",
    "/home/t/ünï",
]


@pytest.mark.parametrize("path", HOSTILE)
def test_the_env_file_path_is_one_shell_word(path: str) -> None:
    line = make_block(env_file=path).splitlines()[1]
    prefix = "/bin/sh -c "
    command = line.split(" * * * ", 1)[1]
    assert command.startswith(prefix)
    (script,) = shlex.split(command[len(prefix) :])
    words = shlex.split(script.split("; ")[2])  # ". <env file>"
    assert words == [".", path]  # one shell word after two rounds of quoting
    assert "\n" not in line


def test_percent_in_a_path_dir_is_escaped_for_cron() -> None:
    line = make_block(home="/home/100%").splitlines()[1]
    assert "%" not in line.replace("\\%", "")
    assert "\\%" in line


def test_no_unescaped_percent_anywhere() -> None:
    block = make_block(home="/h/%x%", scan_every="1h", env_file="/h/e")
    assert re.search(r"(?<!\\)%", block) is None


def test_a_line_over_1000_bytes_is_refused_naming_the_env_file() -> None:
    with pytest.raises(cronblock.CliError) as info:
        make_block(env_file="/home/t/" + "a" * 1000)
    assert info.value.details["field"] == "--env-file"


@pytest.mark.parametrize("value", ["a b", "a‮b", "a\x7fb", "a\tb", "a\x85b", "a\\b"])
def test_line_safe_rejects_separators_controls_and_backslash(value: str) -> None:
    assert not cronblock.line_safe(value)
    assert cronblock.line_safe("a b ü")


# --- finding and replacing the block ------------------------------------------------------------

BLOCK = make_block()


def test_install_into_an_empty_crontab() -> None:
    assert cronblock.install_into(b"", BLOCK) == (BLOCK.encode(), "installed")


def test_install_appends_after_an_unterminated_last_line() -> None:
    new, action = cronblock.install_into(b"0 0 * * * x", BLOCK)
    assert action == "installed"
    assert new == b"0 0 * * * x\n" + BLOCK.encode()


def test_install_replaces_only_the_block_byte_for_byte() -> None:
    before = b"MAILTO=a\r\n# note \xff\xfe\r\n0 1 * * * a\n"
    after = b"\n5 5 * * * z\r\n0 0 * * * last-no-newline"
    old = f"{START}\n1 1 * * * old\n{END}\n".encode()
    new, action = cronblock.install_into(before + old + after, BLOCK)
    assert action == "replaced"
    assert new == before + BLOCK.encode() + after


def test_install_is_idempotent() -> None:
    first, _ = cronblock.install_into(b"x\n", BLOCK)
    second, action = cronblock.install_into(first, BLOCK)
    assert (second, action) == (first, "unchanged")


def test_a_block_that_ends_the_file_without_a_newline_is_recognized() -> None:
    data = f"a\n{START}\nold\n{END}".encode()
    new, action = cronblock.install_into(data, BLOCK)
    assert action == "replaced" and new == b"a\n" + BLOCK.encode()
    assert cronblock.remove_from(data) == (b"a\n", "removed", f"{START}\nold\n{END}".encode())


def test_crlf_markers_are_recognized_and_replaced() -> None:
    data = f"a\r\n{START}\r\nold\r\n{END}\r\nb\r\n".encode()
    new, action = cronblock.install_into(data, BLOCK)
    assert action == "replaced"
    assert new == b"a\r\n" + BLOCK.encode() + b"b\r\n"


@pytest.mark.parametrize(
    "text",
    [
        f"{START}\n",
        f"{END}\n",
        f"{END}\n{START}\n",
        f"{START}\n{START}\n{END}\n",
        f"{START}\n{END}\n{END}\n",
        f"{START}\n{END}\n{START}\n{END}\n",
        f"{START}\n{START}\n{END}\n{END}\n",
    ],
)
def test_a_malformed_structure_is_refused_for_both_commands(text: str) -> None:
    for fn in (lambda d: cronblock.install_into(d, BLOCK), cronblock.remove_from):
        with pytest.raises(cronblock.CliError) as info:
            fn(text.encode())
        assert info.value.exit_code == 20
        assert info.value.details["reason"] == "cron_block_malformed"


@pytest.mark.parametrize(
    "line",
    [
        f"{START} ",
        f" {START}",
        f"{START}\r\r",
        f"#{START}",
        f"{START}x",
        f"echo '{START}'",
        f"{START}\t",
        "# SELF-IMPROVE MANAGED",
        f"{END} extra",
    ],
)
def test_near_markers_are_ordinary_lines(line: str) -> None:
    data = f"{line}\n0 0 * * * x\n".encode()
    new, action = cronblock.install_into(data, BLOCK)
    assert action == "installed" and new == data + BLOCK.encode()
    assert cronblock.remove_from(data) == (data, "absent", b"")


def test_remove_keeps_everything_else_and_is_idempotent() -> None:
    data = f"a\n{START}\nx\n{END}\nb".encode()
    new, action, removed = cronblock.remove_from(data)
    assert (new, action) == (b"a\nb", "removed") and removed == f"{START}\nx\n{END}\n".encode()
    assert cronblock.remove_from(new) == (new, "absent", b"")


def test_remove_of_a_lone_block_leaves_an_empty_crontab() -> None:
    assert cronblock.remove_from(BLOCK.encode())[0] == b""


def test_display_sanitizes_and_caps_untrusted_block_text() -> None:
    text = cronblock.display(b"ok\n\x1b[31mred\x00\xff\xe2\x80\xae\n")
    assert "\x1b" not in text and "\x00" not in text and "‮" not in text
    assert len(cronblock.display(b"a" * 100000)) == cronblock.DISPLAY_MAX


# --- the commands through the CLI ---------------------------------------------------------------


def test_install_writes_the_block_through_stdin_only(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put("MAILTO=me\n")
    code, out, _ = run(capsys, "cron", "install", "--scan-every", "1h", "--json")
    assert code == 0
    doc = json.loads(out)
    assert_valid(doc, "cli/cron-install.json")
    assert doc["action"] == "installed"
    stored = (crontab.get() or b"").decode()
    assert stored == "MAILTO=me\n" + doc["block"]
    assert [c["argv"] for c in crontab.calls() if c["stdin_bytes"]] == [["-"]]
    assert all(c["argv"] in (["-l"], ["-"]) for c in crontab.calls())


def test_the_crontab_child_gets_a_minimal_environment(
    crontab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "x")
    monkeypatch.setenv("EDITOR", "vi")
    run(capsys, "cron", "install")
    env = set(crontab.calls()[0]["env"])
    assert {"SECRET_TOKEN", "EDITOR"}.isdisjoint(env)
    assert env <= {"PATH", "LC_ALL", "LANG", "HOME", "LC_CTYPE"}


def test_install_then_again_is_unchanged_and_writes_once(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "cron", "install", "--json")[0] == 0
    code, out, _ = run(capsys, "cron", "install", "--json")
    assert code == 0 and json.loads(out)["action"] == "unchanged"
    assert crontab.writes() == 1


def test_install_with_other_options_replaces(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "cron", "install")
    code, out, _ = run(capsys, "cron", "install", "--scan-every", "15m", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["action"] == "replaced"
    assert "self-improve scan" in (crontab.get() or b"").decode()
    run(capsys, "cron", "install")
    assert "self-improve scan" not in (crontab.get() or b"").decode()


def test_dry_run_prints_the_block_and_never_writes(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put("keep\n")
    code, out, _ = run(capsys, "cron", "install", "--dry-run", "--json")
    assert code == 0 and json.loads(out)["action"] == "installed"
    assert crontab.get() == b"keep\n" and crontab.writes() == 0
    code, out, _ = run(capsys, "cron", "install", "--dry-run")
    assert code == 0 and START in out and "dry run" in out


def test_uninstall_removes_only_the_block(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put(f"a\n{BLOCK}b".encode())
    code, out, _ = run(capsys, "cron", "uninstall", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["action"] == "removed" and doc["block"] == BLOCK
    assert_valid(doc, "cli/cron-uninstall.json")
    assert crontab.get() == b"a\nb"


def test_uninstall_without_a_block_is_absent_and_writes_nothing(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put("a\n")
    code, out, _ = run(capsys, "cron", "uninstall", "--json")
    doc = json.loads(out)
    assert code == 0 and doc == {"action": "absent", "block": ""}
    assert_valid(doc, "cli/cron-uninstall.json")
    assert crontab.writes() == 0


def test_uninstall_with_no_crontab_at_all_is_absent(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "cron", "uninstall", "--json")
    assert code == 0 and json.loads(out)["action"] == "absent"
    assert crontab.writes() == 0


def test_uninstall_dry_run_reports_without_writing(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put(BLOCK)
    code, out, _ = run(capsys, "cron", "uninstall", "--dry-run", "--json")
    assert code == 0 and json.loads(out)["action"] == "removed"
    assert crontab.get() == BLOCK.encode()


def test_uninstall_output_never_carries_control_text_from_the_crontab(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put(f"{START}\n\x1b]0;evil\x07\n{END}\n")
    code, out, _ = run(capsys, "cron", "uninstall", "--json")
    assert code == 0 and "\x1b" not in out and "\x07" not in out


def test_non_utf8_and_crlf_lines_survive_an_install(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    original = b"# caf\xe9\r\n0 0 * * * a\r\n\r\nlast"
    crontab.put(original)
    assert run(capsys, "cron", "install")[0] == 0
    assert (crontab.get() or b"").startswith(original + b"\n")
    assert run(capsys, "cron", "uninstall")[0] == 0
    assert crontab.get() == original + b"\n"


def test_a_malformed_block_exits_20_and_changes_nothing(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.put(f"x\n{START}\ny\n")
    for verb in ("install", "uninstall"):
        code, out, _ = run(capsys, "cron", verb, "--json")
        assert code == 20
        assert json.loads(out)["error"]["details"]["reason"] == "cron_block_malformed"
    assert crontab.get() == f"x\n{START}\ny\n".encode()
    assert crontab.writes() == 0


# --- crontab failure modes ----------------------------------------------------------------------

FAILURES = {
    "list nonzero": ("list", {"exit": 2, "stderr": "boom secret-text"}),
    "list exit 1 empty stderr": ("list", {"exit": 1}),
    "list exit 1 other error": ("list", {"exit": 1, "stderr": "you are not allowed"}),
    "list exit 1 with output": ("list", {"exit": 1, "stdout_hex": "61", "stderr": "no crontab"}),
    "write nonzero": ("write", {"exit": 1, "stderr": "bad entry secret-text"}),
}


@pytest.mark.parametrize("name", list(FAILURES))
@pytest.mark.parametrize("verb", ["install", "uninstall"])
def test_a_failing_crontab_is_exit_12_with_the_fixed_message(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str], name: str, verb: str
) -> None:
    step, spec = FAILURES[name]
    if step == "write" and verb == "uninstall":
        crontab.put(BLOCK)
    crontab.script(step, spec)
    code, out, err = run(capsys, "cron", verb, "--json")
    assert code == 12, (name, verb)
    error = json.loads(out)["error"]
    assert error["code"] == "failed"
    assert error["details"] == {"reason": "crontab_unavailable", "retryable": True}
    assert error["message"] == "The crontab is unavailable."
    assert "secret-text" not in out + err
    assert crontab.get() in (None, BLOCK.encode())


def test_crontab_not_installed_is_exit_12(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gateway, "CRONTAB_PROGRAM", "no-such-cron-program-xyz")
    code, out, _ = run(capsys, "cron", "install", "--json")
    assert code == 12 and json.loads(out)["error"]["details"]["reason"] == "crontab_unavailable"


def test_a_hung_crontab_is_killed_and_reported(
    crontab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gateway, "CRONTAB_TIMEOUT", 0.3)
    monkeypatch.setattr(gateway, "DEFAULT_GRACE", 0.2)
    crontab.script("list", {"delay": 30})
    code, _, _ = run(capsys, "cron", "install")
    assert code == 12


def test_an_oversized_crontab_is_never_rewritten(
    crontab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gateway, "CRONTAB_MAX_BYTES", 1000)
    big = b"# " + b"x" * 5000 + b"\n"
    crontab.put(big)
    code, _, _ = run(capsys, "cron", "install")
    assert code == 12 and crontab.get() == big and crontab.writes() == 0


def test_a_missing_crontab_is_created(
    crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    assert crontab.get() is None
    assert run(capsys, "cron", "install")[0] == 0
    assert BLOCK_RE.match((crontab.get() or b"").decode())


def test_an_edit_between_the_two_reads_is_redone(
    crontab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = gateway.crontab_read
    state = {"n": 0}

    def racing() -> gateway.CrontabResult:
        state["n"] += 1
        result = real()
        if state["n"] == 1:
            crontab.put("added-by-someone\n")
        return result

    monkeypatch.setattr(gateway, "crontab_read", racing)
    assert run(capsys, "cron", "install")[0] == 0
    assert (crontab.get() or b"").startswith(b"added-by-someone\n")


def test_a_write_that_does_not_stick_is_exit_12(
    crontab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        gateway, "crontab_write", lambda data: gateway.CrontabResult(0, b"", b"")
    )
    assert run(capsys, "cron", "install")[0] == 12


# --- the env file -------------------------------------------------------------------------------


@pytest.fixture
def envf(isolated_environment: Path) -> Path:
    path = isolated_environment / "env"
    path.write_text("# comment\nexport FOO=bar\nBAZ='a b'\n\nQ=\"x y\"  # trailing\n")
    path.chmod(0o600)
    return path


def test_a_good_env_file_is_sourced_first(
    crontab: FakeCrontab, envf: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "cron", "install", "--env-file", str(envf), "--json")
    assert code == 0
    assert f". {envf}; exec self-improve prune" in json.loads(out)["block"]


def test_the_env_file_content_is_never_in_the_output_or_argv(
    crontab: FakeCrontab, envf: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    envf.write_text("TOKEN=hunter2\n$(evil)\n")
    code, out, err = run(capsys, "cron", "install", "--env-file", str(envf), "--json")
    assert code == 2
    assert "hunter2" not in out + err and "evil" not in out + err
    assert json.loads(out)["error"]["details"] == {"field": "--env-file"}
    assert crontab.calls() == []


def _bad_env_cases(home: Path) -> dict[str, Path]:
    cases: dict[str, Path] = {}

    def make(name: str, text: bytes = b"A=1\n", mode: int = 0o600) -> Path:
        p = home / name
        p.write_bytes(text)
        p.chmod(mode)
        return p

    cases["group_writable"] = make("gw", mode=0o620)
    cases["other_writable"] = make("ow", mode=0o602)
    cases["too_large"] = make("big", b"A=1\n" + b"#" * 70000 + b"\n")
    cases["bad_content_cmd"] = make("cmd", b"rm -rf x\n")
    cases["bad_content_subst"] = make("sub", b"A=$(id)\n")
    cases["bad_content_tick"] = make("tick", b"A=`id`\n")
    cases["bad_content_semicolon"] = make("semi", b"A=1; id\n")
    cases["bad_content_dq_dollar"] = make("dq", b'A="$HOME"\n')
    cases["bad_content_multiline"] = make("ml", b"A='x\ny'\n")
    cases["bad_content_cr"] = make("cr", b"A=1\r\n")
    cases["bad_content_nul"] = make("nul", b"A=1\x00\n")
    cases["bad_content_utf8"] = make("u8", b"A=\xff\n")
    cases["bad_content_source"] = make("src", b". /etc/profile\n")
    link = home / "link"
    link.symlink_to(make("target"))
    cases["symlink"] = link
    cases["not_regular"] = home / "adir"
    cases["not_regular"].mkdir()
    cases["missing"] = home / "nope"
    return cases


def test_each_bad_env_file_is_a_usage_error_naming_the_flag(
    crontab: FakeCrontab, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, path in _bad_env_cases(isolated_environment).items():
        code, out, err = run(capsys, "cron", "install", "--env-file", str(path), "--json")
        assert code == 2, name
        assert json.loads(out)["error"]["details"] == {"field": "--env-file"}, name
        assert "hunter2" not in err
    assert crontab.get() is None


def test_env_file_problem_reasons(isolated_environment: Path) -> None:
    for name, path in _bad_env_cases(isolated_environment).items():
        assert envfile.problem(str(path)) is not None, name
    assert envfile.problem(str(isolated_environment / "gw")) == "group_writable"
    assert envfile.problem(str(isolated_environment / "cmd")) == "bad_content"
    assert envfile.problem(str(isolated_environment / "link")) == "symlink"
    assert envfile.problem(str(isolated_environment / "big")) == "too_large"


def test_a_foreign_owned_env_file_is_refused(
    envf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert envfile.problem(str(envf)) is None
    monkeypatch.setattr(gateway, "uid", lambda: os.getuid() + 1)
    assert envfile.problem(str(envf)) in ("unsafe_directory", "foreign_owner")


def test_a_symlinked_or_writable_directory_above_the_env_file_is_refused(
    isolated_environment: Path,
) -> None:
    real = isolated_environment / "real"
    real.mkdir()
    real.chmod(0o755)
    (real / "env").write_text("A=1\n")
    (real / "env").chmod(0o600)
    (isolated_environment / "viadir").symlink_to(real)
    assert envfile.problem(str(isolated_environment / "viadir" / "env")) == "unsafe_directory"
    assert envfile.problem(str(real / "env")) is None
    real.chmod(0o777)
    assert envfile.problem(str(real / "env")) == "unsafe_directory"
    real.chmod(0o755)


@pytest.mark.parametrize(
    "path",
    ["rel", "/a/../b", "/a/./b", "/a//b", "/a/", "//a", "/", "/a/b%c", "/a/b\nc", "/a/\x00", ""],
)
def test_lexical_env_file_paths(path: str) -> None:
    assert not envfile.lexical_ok(path)


def test_lexical_accepts_awkward_but_safe_paths() -> None:
    for path in HOSTILE:
        assert envfile.lexical_ok(path), path


# --- the config safety check ---------------------------------------------------------------------


def test_install_refuses_an_unsafe_config_with_exit_20(
    crontab: FakeCrontab, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir(parents=True)
    cfg.chmod(0o777)
    code, out, _ = run(capsys, "cron", "install", "--json")
    cfg.chmod(0o755)
    assert code == 20
    assert json.loads(out)["error"]["details"]["reason"] == "config_unsafe"
    assert crontab.calls() == []


# --- the real crontab can never be reached by the suite ------------------------------------------


@pytest.mark.parametrize(
    "program",
    ["/usr/bin/crontab", "/bin/crontab", "/usr/sbin/crontab", "/nonexistent/crontab", "crontab"],
)
def test_the_guard_refuses_any_crontab_but_the_fake(
    program: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # no fakebin: a bare name finds the real one
    with pytest.raises(RealExecRefused):
        subprocess.run([program, "-l"], check=False)
    with pytest.raises(RealExecRefused):
        gateway.crontab_read() if program == "crontab" else os.execv(program, [program, "-l"])


def test_the_guard_refuses_a_link_to_a_crontab(tmp_path: Path) -> None:
    link = tmp_path / "harmless"
    link.symlink_to("/usr/bin/crontab")
    with pytest.raises(RealExecRefused):
        subprocess.run([str(link), "-l"], check=False)


def test_the_fake_refuses_anything_but_list_and_stdin(
    crontab: FakeCrontab, fakebin: Path
) -> None:
    for args in (["-e"], ["-r"], ["-u", "x"], ["-l", "-"], []):
        r = subprocess.run(["crontab", *args], capture_output=True, check=False)
        assert r.returncode == 98, args
    assert crontab.get() is None


def test_the_fake_does_nothing_without_a_test_state_directory(
    isolated_environment: Path, fakebin: Path
) -> None:
    r = subprocess.run(["crontab", "-l"], capture_output=True, check=False)
    assert r.returncode == 99
