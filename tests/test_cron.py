"""``cron install|uninstall``: block text, crontab handling, env file checks, failure modes.

Every crontab call goes to the fake in ``tests/fakebin``; the real one is never run.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from self_improve import cli, cronblock, envfile, gateway, idgrammar
from self_improve.cronblock import END, START

from . import execguard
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


# --- the block text -----------------------------------------------------------------------------


def test_default_block_holds_only_the_daily_prune(golden) -> None:  # noqa: ANN001
    block = make_block(user="alice")
    assert BLOCK_RE.match(block)
    golden.check("cron_block_default.txt", block)


def test_block_with_scan_and_env_file(golden) -> None:  # noqa: ANN001
    block = make_block(user="alice", scan_every="30m", env_file="/home/t/.env sp")
    golden.check("cron_block_scan_env.txt", block)


@pytest.mark.parametrize(
    ("name", "every"),
    [
        ("cron_block_scan_bare.txt", "15"),
        ("cron_block_scan_60m.txt", "60m"),
        ("cron_block_scan_6h.txt", "6h"),
        ("cron_block_scan_24h.txt", "24h"),
    ],
)
def test_scan_interval_forms_golden(golden, name: str, every: str) -> None:  # noqa: ANN001
    golden.check(name, make_block(user="alice", scan_every=every))


@pytest.mark.parametrize("scan_every", [None, "5", "1h", "24h"])
@pytest.mark.parametrize("env_file", [None, "/home/t/env"])
def test_the_block_can_never_accept_or_undo(scan_every: str | None, env_file: str | None) -> None:
    block = make_block(scan_every=scan_every, env_file=env_file)
    for word in ("accept", "undo", "--yes", "resolve", "reject"):
        assert word not in block


def cron_scripts(block: str) -> list[str]:
    """The ``sh -c`` script of every command line of ``block``, as cron would hand it over."""
    scripts = []
    for line in block.splitlines()[1:-1]:
        command = line.split(" ", 5)[5].replace("\\%", "%")  # cron turns \% into %
        words = shlex.split(command)
        assert words[:2] == ["/bin/sh", "-c"] and len(words) == 3
        scripts.append(words[2])
    return scripts


def sh_n(script: str) -> int:
    """Exit status of ``/bin/sh -n`` (parse only) on ``script`` fed on stdin."""
    run = subprocess.run(["/bin/sh", "-n"], input=script.encode(), capture_output=True, check=False)
    return run.returncode


def test_sh_n_can_fail() -> None:
    assert sh_n("exec true\n") == 0
    assert sh_n("echo 'unterminated\n") != 0
    assert sh_n("if then\n") != 0


HOSTILE_HOMES = ["/home/it's", "/home/$x", "/home/`id`", "/home/a;b", "/home/100%", '/home/a"b']


@pytest.mark.parametrize("home", ["/home/t", *HOSTILE_HOMES])
@pytest.mark.parametrize("scan_every", [None, "5", "24h"])
@pytest.mark.parametrize("env_file", [None, "/home/t/e", *HOSTILE])
def test_every_generated_script_parses_with_sh_n(
    home: str, scan_every: str | None, env_file: str | None
) -> None:
    scripts = cron_scripts(make_block(home=home, scan_every=scan_every, env_file=env_file))
    assert len(scripts) == (1 if scan_every is None else 2)
    assert [sh_n(script) for script in scripts] == [0] * len(scripts)


def test_a_hostile_path_stays_inside_one_shell_word_in_every_script() -> None:
    for script in cron_scripts(make_block(home="/home/it's;id", env_file="/h/a$(id)`id`")):
        first = shlex.split(script.split("; ")[0])  # PATH=<one word>
        assert len(first) == 1 and first[0].startswith("PATH=/home/it's;id/.local/bin:")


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


def test_a_tool_dir_with_a_colon_or_backslash_is_skipped_from_the_baked_path(
    tmp_path: Path,
) -> None:
    good = tmp_path / "good"
    good.mkdir()
    dirs = [good]
    for name in ("co:lon", "back\\slash"):
        bad = tmp_path / name
        bad.mkdir()
        dirs.append(bad)
    for directory in dirs:
        (directory / "claude").write_text("x")
        (directory / "claude").chmod(0o755)
    # the first match per tool wins; the unusable ones are skipped, not replaced by a later dir
    assert cronblock.tool_dirs(str(dirs[1])) == []
    assert cronblock.tool_dirs(str(dirs[2])) == []
    value = cronblock.path_value("/home/t", os.pathsep.join(str(d) for d in dirs[1:]))
    assert value == "/home/t/.local/bin:/usr/local/bin:/usr/bin:/bin"
    assert cronblock.tool_dirs(str(good)) == [str(good)]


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
def test_an_unusable_home_is_refused_as_internal(home: str) -> None:
    with pytest.raises(cronblock.CliError, match="home directory") as info:
        cronblock.path_value(home, "")
    assert info.value.condition.code == "internal"
    assert info.value.exit_code == 1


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


@pytest.mark.parametrize("value", ["05m", "005", "01h", "060m", "00", "0", "00005", "0h", "024h"])
def test_scan_every_refuses_leading_zeros(value: str) -> None:
    with pytest.raises(cronblock.CliError) as info:
        idgrammar.scan_every_arg(value)
    assert info.value.exit_code == 2 and info.value.details["field"] == "--scan-every"


@pytest.mark.parametrize("value", ["05m", "005", "01h", "060m"])
def test_cron_install_exits_2_for_a_leading_zero_interval(
    value: str, crontab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "cron", "install", "--scan-every", value, "--json")
    assert code == 2 and json.loads(out)["error"]["details"] == {"field": "--scan-every"}
    assert crontab.calls() == []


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


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("", os.defpath),
        ("relative", os.defpath),
        (":", os.defpath),
        ("rel:/a::/b:.", "/a:/b"),
        ("/x/y", "/x/y"),
    ],
)
def test_the_crontab_child_path_keeps_only_absolute_entries(
    path: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", path)
    assert gateway._crontab_env()["PATH"] == expected


def test_an_unset_path_gives_the_default_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PATH", raising=False)
    assert gateway._crontab_env()["PATH"] == os.defpath


def test_install_works_with_relative_path_entries(
    crontab: FakeCrontab,
    fakebin: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(
        "PATH", os.pathsep.join(["", "rel", str(fakebin), str(Path(sys.executable).parent)])
    )
    assert run(capsys, "cron", "install")[0] == 0
    assert crontab.writes() == 1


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
    monkeypatch.setattr(gateway, "crontab_write", lambda data: gateway.CrontabResult(0, b"", b""))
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
    envf.chmod(0o620)  # refused for its mode, and the message must not carry the text
    code, out, err = run(capsys, "cron", "install", "--env-file", str(envf), "--json")
    assert code == 2
    assert "hunter2" not in out + err and "evil" not in out + err
    assert json.loads(out)["error"]["details"] == {"field": "--env-file"}
    assert crontab.calls() == []


@pytest.mark.parametrize(
    "content",
    [b"rm -rf x\n", b"PATH=/evil\n", b"LD_PRELOAD=/x.so\n", b"A=$(id)\n", b"\xff\x00\r\n", b""],
)
def test_the_env_file_content_is_not_inspected(isolated_environment: Path, content: bytes) -> None:
    path = isolated_environment / "anything"
    path.write_bytes(content)
    path.chmod(0o600)
    assert envfile.problem(str(path)) is None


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
    assert envfile.problem(str(isolated_environment / "link")) == "symlink"
    assert envfile.problem(str(isolated_environment / "big")) == "too_large"


def test_a_foreign_owned_env_file_is_refused(envf: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert envfile.problem(str(envf)) is None
    real = gateway.read_nofollow

    def read_as_other_owner(path: str, max_bytes: int) -> gateway.FileRead:
        return dataclasses.replace(real(path, max_bytes), uid=os.getuid() + 1)

    monkeypatch.setattr(gateway, "read_nofollow", read_as_other_owner)  # only the file differs
    assert envfile.problem(str(envf)) == "foreign_owner"


def test_an_env_file_outside_the_home_is_checked_one_directory_up_only(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = tmp_path_factory.mktemp("outside")
    nested = top / "a" / "b"
    nested.mkdir(parents=True)
    path = nested / "env"
    path.write_text("A=1\n")
    path.chmod(0o600)
    assert not str(path).startswith(gateway.home_dir())
    nested.chmod(0o700)
    top.chmod(0o777)  # above the parent: not looked at
    assert envfile.problem(str(path)) is None
    top.chmod(0o700)
    nested.chmod(0o777)  # the parent: refused
    assert envfile.problem(str(path)) == "unsafe_directory"
    nested.chmod(0o700)
    assert envfile.problem(str(path)) is None
    monkeypatch.setattr(gateway, "uid", lambda: os.getuid() + 1)  # a parent owned by someone else
    assert envfile.problem(str(path)) == "unsafe_directory"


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
def test_the_guard_refuses_any_crontab_but_the_fake(program: str) -> None:
    """Fake argv only: nothing here can reach a real crontab even if the guard regresses."""
    env = {"PATH": "/usr/bin:/bin"}  # no fakebin: a bare name would find the real one
    with pytest.raises(RealExecRefused):
        execguard.check(program, env)
    with pytest.raises(RealExecRefused):
        execguard._crontab_check(program, program if program.startswith("/") else None)


def test_the_guard_accepts_the_fake_crontab() -> None:
    execguard.check("crontab", {"PATH": str(execguard.FAKEBIN)})
    execguard.check(str(execguard.FAKEBIN / "crontab"))


def test_the_guard_refuses_a_link_to_a_crontab(tmp_path: Path) -> None:
    target = tmp_path / "crontab"
    target.write_text("")
    target.chmod(0o755)
    link = tmp_path / "harmless"
    link.symlink_to(target)
    with pytest.raises(RealExecRefused):
        execguard.check(str(link))


def test_the_wrapped_popen_refuses_a_crontab_path() -> None:
    with pytest.raises(RealExecRefused):
        subprocess.run(["/nonexistent-dir/crontab", "-l"], check=False)


def test_the_guard_uses_the_env_given_to_an_exec_call(tmp_path: Path) -> None:
    tool = tmp_path / "zz-no-such-tool"
    tool.write_text("")
    tool.chmod(0o755)
    env = {"PATH": str(tmp_path)}
    with pytest.raises(RealExecRefused):
        execguard.check("zz-no-such-tool", env)
    execguard.check("zz-no-such-tool")  # not on this process's PATH: harmless not-found
    with pytest.raises(RealExecRefused):
        os.posix_spawnp("zz-no-such-tool", ["zz-no-such-tool"], env)
    with pytest.raises(RealExecRefused):
        os.execvpe("zz-no-such-tool", ["zz-no-such-tool"], env)
    with pytest.raises(RealExecRefused):
        os.spawnvpe(os.P_NOWAIT, "zz-no-such-tool", ["zz-no-such-tool"], env)


def test_exec_env_finds_the_env_argument_of_each_call_form() -> None:
    env = {"PATH": "/x"}
    assert execguard.exec_env("execvpe", (["a"], env), {}) == env
    assert execguard.exec_env("execve", (["a"], env), {}) == env
    assert execguard.exec_env("execlpe", ("a", env), {}) == env
    assert execguard.exec_env("execle", ("a", env), {}) == env
    assert execguard.exec_env("spawnvpe", (["a"], env), {}) == env
    assert execguard.exec_env("spawnlpe", ("a", env), {}) == env
    assert execguard.exec_env("posix_spawnp", (["a"], env), {}) == env
    assert execguard.exec_env("posix_spawn", (["a"],), {"env": env}) == env
    assert execguard.exec_env("execvp", (["a"],), {}) is None
    assert execguard.exec_env("spawnvp", (["a"],), {}) is None


def test_only_the_exact_sh_syntax_check_may_run_a_shell() -> None:
    for argv in (
        ["/bin/sh", "-c", "id"],
        ["/bin/sh", "-n", "x"],
        ["/bin/sh"],
        ["/bin/sh", "-n", "-c", "id"],
    ):
        with pytest.raises(RealExecRefused):
            subprocess.run(argv, check=False)
    with pytest.raises(RealExecRefused):
        subprocess.run(["/bin/bash", "-n"], input=b"", check=False)


def test_the_fake_refuses_anything_but_list_and_stdin(crontab: FakeCrontab, fakebin: Path) -> None:
    for args in (["-e"], ["-r"], ["-u", "x"], ["-l", "-"], []):
        r = subprocess.run(["crontab", *args], capture_output=True, check=False)
        assert r.returncode == 98, args
    assert crontab.get() is None


def test_the_fake_does_nothing_without_a_test_state_directory(
    isolated_environment: Path, fakebin: Path
) -> None:
    r = subprocess.run(["crontab", "-l"], capture_output=True, check=False)
    assert r.returncode == 99


HOSTILE_ENV_NAMES = [
    "/h/with space.env",
    "/h/semi;colon.env",
    "/h/it's.env",
    '/h/dq"uote.env',
    "/h/$(touch x).env",
    "/h/`id`.env",
    "/h/#hash.env",
    "/h/100%.env",
    "/h/a=b.env",
    "/h/back\\slash.env",
    "/h/\\%.env",
    "/h/\u00fcn\u00efc\u00f6de\u2603.env",
]


@pytest.mark.parametrize("name", HOSTILE_ENV_NAMES)
def test_parse_block_reads_back_what_build_block_wrote(name: str) -> None:
    block = cronblock.build_block(
        user="tester", home="/h", path_env="/usr/bin", scan_every="1h", env_file=name
    )
    info = cronblock.parse_block(block.encode())
    assert info.env_file == name and info.has_scan is True


def test_parse_block_without_env_file_or_scan() -> None:
    block = cronblock.build_block(
        user="tester", home="/h", path_env="/usr/bin", scan_every=None, env_file=None
    )
    assert cronblock.parse_block(block.encode()) == cronblock.BlockInfo(False, None)
