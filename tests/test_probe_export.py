"""``validate --probe`` and ``export`` (issue #41).

The siblings and ``crontab`` are the fakes in ``tests/fakebin``; the real ones are never run.
"""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from self_improve import audit, auditexport, cli, gateway, retro, store
from self_improve.errors import CliError

from .fakecron import FakeCrontab
from .fakes import FakeScript
from .golden import Golden
from .schemacheck import assert_valid
from .test_audit import context as audit_context
from .test_draft import good_doc, make_launch
from .test_list_show import T0, put

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def private_home(isolated_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for directory in (isolated_environment, isolated_environment / ".config"):
        directory.chmod(0o755)
    monkeypatch.setattr(gateway, "now", lambda: NOW)


@pytest.fixture
def good(fake_script: FakeScript, isolated_environment: Path) -> FakeScript:
    FakeCrontab(isolated_environment / ".fake-crontab")
    fake_script.script("claude-session", "start_dry_run", {"doc": good_doc(make_launch())})
    return fake_script


def probe(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = cli.main(["validate", "--probe", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert_valid(doc, "cli/validate.json")
    return code, doc


def checks(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in doc["checks"]}


# --- validate --probe ------------------------------------------------------------------------


def test_probe_against_the_fakes_passes(
    good: FakeScript, capsys: pytest.CaptureFixture[str], golden: Golden
) -> None:
    code, doc = probe(capsys)
    assert code == 0 and doc["ok"] is True
    assert [c["name"] for c in doc["checks"]][-2:] == ["launch_plan", "retro_list"]
    assert checks(doc)["launch_plan"] == {"name": "launch_plan", "ok": True, "reason": None}
    assert checks(doc)["retro_list"]["ok"] is True
    golden.check_json("validate_probe.json", {**doc, "unicode_version": "<unicode>"})


def test_probe_runs_the_dry_run_once_and_lists_one_row(good: FakeScript) -> None:
    assert cli.main(["validate", "--probe", "--json"]) == 0
    calls = good.calls()
    dry = [c for c in calls if c["step"] == "start_dry_run"]
    assert len(dry) == 1 and "--dry-run" in dry[0]["argv"]
    assert [c["step"] for c in calls if c["tool"] == "claude-session"] == [
        "version", "start_dry_run",
    ]  # fmt: skip
    listing = [c for c in calls if c["step"] == "retro_list"]
    assert [c["argv"] for c in listing] == [["retro", "list", "--json", "--limit", "1"]]
    assert not [c for c in calls if c["step"] in ("start", "exec", "resume", "retro_show")]


def test_probe_starts_no_session_and_leaves_self_improve_state_untouched(
    good: FakeScript, isolated_environment: Path
) -> None:
    def tree() -> list[Path]:
        return sorted(
            p.relative_to(isolated_environment)
            for p in isolated_environment.rglob("*")
            if ".fake-crontab" not in p.parts
        )

    before = tree()
    assert cli.main(["validate", "--probe", "--json"]) == 0
    assert tree() == before
    assert not (isolated_environment / ".local/state/self-improve").exists()


def test_offline_validate_makes_no_session_call(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["validate", "--json"]) == 0
    assert [c["step"] for c in good.calls()] == ["version", "version"]


def test_probe_with_zero_retro_rows_passes_with_no_rows(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.script(
        "session-audit", "retro_list", {"raw": json.dumps({"retros": [], "truncated": False})}
    )
    code, doc = probe(capsys)
    assert code == 0
    assert checks(doc)["retro_list"] == {"name": "retro_list", "ok": True, "reason": "no_rows"}


@pytest.mark.parametrize("field", ["key", "superseded"])
def test_probe_names_retro_list_when_a_read_field_is_removed(
    good: FakeScript, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    row = {
        "id": "ra-abcdefgh", "state": "done", "key": "a" * 64, "superseded": False,
        "reason": None, "created_at": "2026-01-01T00:00:00Z",
    }  # fmt: skip
    del row[field]
    good.script(
        "session-audit", "retro_list", {"raw": json.dumps({"retros": [row], "truncated": False})}
    )
    code, doc = probe(capsys)
    assert code == 12 and doc["ok"] is False
    assert checks(doc)["retro_list"] == {
        "name": "retro_list", "ok": False, "reason": "retro_list_mismatch",
    }  # fmt: skip
    assert checks(doc)["launch_plan"]["ok"] is True  # independent checks
    assert doc["error"]["code"] == "failed"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        json.dumps({"retros": "x", "truncated": False}),
        json.dumps({"retros": [], "truncated": "no"}),
        json.dumps({"retros": [{"key": "short", "superseded": False}], "truncated": False}),
        json.dumps({"retros": [{"key": "a" * 64, "superseded": "no"}], "truncated": False}),
        json.dumps({"retros": [{"key": "a" * 64, "superseded": False}] * 2, "truncated": False}),
    ],
)
def test_probe_rejects_a_malformed_retro_list(
    good: FakeScript, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    good.script("session-audit", "retro_list", {"raw": raw})
    code, doc = probe(capsys)
    assert code == 12 and checks(doc)["retro_list"]["ok"] is False


def test_probe_retro_list_exit_failure_is_a_session_audit_error(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.fail("session-audit", "retro_list", code=12)
    code, doc = probe(capsys)
    assert code == 12 and checks(doc)["retro_list"]["reason"] == "session_audit_error"


def test_probe_launch_plan_failure_is_named_and_hides_the_rest(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.script("claude-session", "start_dry_run", {"raw": "SECRET-SIBLING-TEXT"})
    code, doc = probe(capsys)
    assert code == 12
    assert checks(doc)["launch_plan"] == {
        "name": "launch_plan", "ok": False, "reason": "claude_session_error",
    }  # fmt: skip
    assert checks(doc)["retro_list"]["ok"] is True
    assert "SECRET-SIBLING-TEXT" not in json.dumps(doc)


def test_probe_launch_plan_catches_a_removed_field(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.script("claude-session", "start_dry_run", {"doc": good_doc(make_launch(), tools=[])})
    code, doc = probe(capsys)
    assert code == 12 and checks(doc)["launch_plan"]["reason"] == "launch_settings_mismatch"


def test_probe_missing_sibling_is_a_failed_check(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_a: Any, **_k: Any) -> gateway.CallResult:
        return gateway.CallResult((), None, "", "", error="FileNotFoundError")

    monkeypatch.setattr(gateway, "run", missing)
    code, doc = probe(capsys)
    assert code == 12
    assert checks(doc)["retro_list"]["reason"] == "session_audit_missing"


def test_probe_check_without_a_session_audit_version_still_runs_independently(
    good: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    good.script("session-audit", "version", {"raw": "session-audit 0.1.0"})
    code, doc = probe(capsys)
    assert code == 12
    assert checks(doc)["session_audit"]["reason"] == "session_audit_too_old"
    assert checks(doc)["retro_list"]["ok"] is True


def test_probe_text_output(good: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate", "--probe"]) == 0
    out = capsys.readouterr().out
    assert "ok   launch_plan\n" in out and "ok   retro_list\n" in out


def probe_list_with(good: FakeScript, raw: str) -> str:
    good.script("session-audit", "retro_list", {"raw": raw})
    return retro.probe_list()


def one_row(**over: Any) -> str:
    row = {"key": "a" * 64, "superseded": False, **over}
    return json.dumps({"retros": [row], "truncated": False})


def test_probe_list_accepts_a_row_with_a_hex_key_and_a_boolean(good: FakeScript) -> None:
    assert probe_list_with(good, one_row()) == "rows"
    assert probe_list_with(good, one_row(superseded=True, extra="ignored")) == "rows"


def test_probe_list_zero_rows_is_no_rows(good: FakeScript) -> None:
    assert probe_list_with(good, json.dumps({"retros": [], "truncated": False})) == "no_rows"


@pytest.mark.parametrize(
    "raw",
    [
        one_row(key="A" * 64),
        one_row(key="a" * 63),
        one_row(key=5),
        one_row(superseded=1),
        one_row(superseded="no"),
        json.dumps({"retros": [{"superseded": False}], "truncated": False}),
        json.dumps({"retros": [{"key": "a" * 64}], "truncated": False}),
        json.dumps({"retros": ["x"], "truncated": False}),
        json.dumps({"retros": [{"key": "a" * 64, "superseded": False}] * 2, "truncated": False}),
        json.dumps({"retros": [], "truncated": 0}),
        json.dumps({"retros": []}),
        json.dumps({"truncated": False}),
    ],
)
def test_probe_list_rejects_a_row_that_does_not_match(good: FakeScript, raw: str) -> None:
    assert probe_list_with(good, raw) == "retro_list_mismatch"


@pytest.mark.parametrize("raw", ["not json", "[]", ""])
def test_probe_list_other_than_a_json_object_is_a_session_audit_error(
    good: FakeScript, raw: str
) -> None:
    assert probe_list_with(good, raw) == "session_audit_error"


def test_probe_list_failing_call_is_a_session_audit_error(good: FakeScript) -> None:
    good.fail("session-audit", "retro_list", code=12)
    assert retro.probe_list() == "session_audit_error"


def test_probe_list_missing_program_is_session_audit_missing(
    good: FakeScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_a: Any, **_k: Any) -> gateway.CallResult:
        return gateway.CallResult((), None, "", "", error="FileNotFoundError")

    monkeypatch.setattr(gateway, "run", missing)
    assert retro.probe_list() == "session_audit_missing"


def test_probe_calls_the_sibling_dry_run_with_regular_placeholder_files(
    good: FakeScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run = gateway.run
    seen: list[tuple[str, bool]] = []

    def spy(argv: list[str], **kwargs: Any) -> gateway.CallResult:
        if "--dry-run" in argv:
            for flag, path in zip(argv, argv[1:], strict=False):
                if flag in ("--prompt-file", "--input-file"):
                    seen.append((flag, stat.S_ISREG(os.lstat(path).st_mode)))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(gateway, "run", spy)
    assert cli.main(["validate", "--probe", "--json"]) == 0
    assert seen and all(regular for _flag, regular in seen)
    assert {flag for flag, _ in seen} == {"--prompt-file", "--input-file"}


def test_probe_launch_plan_fails_when_the_dry_run_gets_a_missing_input_file(
    good: FakeScript, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from self_improve import draft

    real_flags = draft.launch_flags

    def pointing_nowhere(launch: Any, **kwargs: Any) -> list[str]:
        return real_flags(launch, **{**kwargs, "prompt_file": "/nonexistent/prompt.md"})

    monkeypatch.setattr(draft, "launch_flags", pointing_nowhere)
    code, doc = probe(capsys)
    assert code == 12
    assert checks(doc)["launch_plan"]["reason"] == "claude_session_error"


def test_probe_scratch_mkdir_failure_leaves_no_temp_directory(
    good: FakeScript, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    real_mkdir = os.mkdir

    def failing(path: Any, *args: Any, **kwargs: Any) -> None:
        if str(path).endswith("/tmp") and "self-improve-probe-" in str(path):
            raise OSError("no space")
        real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", failing)
    assert cli.main(["validate", "--probe", "--json"]) == 12
    assert not list(tmp_path.glob("self-improve-probe-*"))


# --- export ----------------------------------------------------------------------------------


@pytest.fixture
def audit_path(isolated_environment: Path) -> Path:
    return isolated_environment / ".local/state/self-improve/audit.jsonl"


def record_pair(when: datetime, **over: Any) -> str:
    """Write one attempted/applied pair at ``when``; returns the attempt id."""
    gateway_now = gateway.now
    try:
        gateway.now = lambda: when  # type: ignore[assignment]
        pending = audit.prepare(audit_context(**over))
        pending.attempted()
        pending.finish("undone" if over.get("action") == "undo" else "applied")
    finally:
        gateway.now = gateway_now  # type: ignore[assignment]
    return pending.attempt_id


def run_export(capsysbinary: pytest.CaptureFixture[bytes], *argv: str) -> tuple[int, bytes, str]:
    code = cli.main(["export", *argv])
    out, err = capsysbinary.readouterr()
    return code, out, err.decode()


def test_export_prints_exactly_the_file_bytes_and_pairs_by_attempt_id(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    ids = [record_pair(datetime(2026, 11, d, 1, 2, 3, tzinfo=UTC)) for d in (1, 2, 3)]
    code, out, err = run_export(capsysbinary)
    assert code == 0 and err == ""
    assert out == audit_path.read_bytes()
    rows = [json.loads(x) for x in out.splitlines()]
    assert [r["attempt_id"] for r in rows] == [i for i in ids for _ in (0, 1)]
    assert [r["result"] for r in rows] == ["attempted", "applied"] * 3
    for row in rows:
        assert_valid(row, "cli/export.json")


def test_export_output_is_golden(
    audit_path: Path,
    capsysbinary: pytest.CaptureFixture[bytes],
    monkeypatch: pytest.MonkeyPatch,
    golden: Golden,
) -> None:
    counter = iter(range(1, 10))
    monkeypatch.setattr(
        audit,
        "new_attempt_id",
        lambda: "at-" + "abcdefghijklmnopqrstuvwxyz"[next(counter) - 1 :][:1] * 26,
    )
    record_pair(datetime(2026, 11, 1, 1, 2, 3, tzinfo=UTC), decision_ids=("d-1", "d-2"))
    record_pair(
        datetime(2026, 11, 2, 1, 2, 3, 500, tzinfo=UTC), action="undo", target="/w/\u00e9.md"
    )
    _, out, _ = run_export(capsysbinary)
    golden.check("export.jsonl", out.decode("ascii"))


def test_export_json_flag_changes_nothing(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(NOW)
    plain = run_export(capsysbinary)
    code = cli.main(["--json", "export"])
    assert code == 0 and capsysbinary.readouterr().out == plain[1]


def test_export_without_a_log_prints_nothing_and_creates_nothing(
    isolated_environment: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    assert run_export(capsysbinary) == (0, b"", "")
    assert not (isolated_environment / ".local/state/self-improve").exists()


@pytest.mark.parametrize(
    ("since", "kept_days"),
    [
        ("2026-11-02T00:00:00Z", [2, 3]),
        ("2026-11-02T01:02:03Z", [2, 3]),  # inclusive
        ("2026-11-02T01:02:03.000000001Z", [3]),
        ("2027-01-01T00:00:00Z", []),
        ("2000-01-01T00:00:00Z", [1, 2, 3]),
    ],
)
def test_export_since_iso(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes], since: str, kept_days: list[int]
) -> None:
    for d in (1, 2, 3):
        record_pair(datetime(2026, 11, d, 1, 2, 3, tzinfo=UTC))
    code, out, _ = run_export(capsysbinary, "--since", since)
    assert code == 0
    days = sorted({int(json.loads(x)["ts"][8:10]) for x in out.splitlines()})
    assert days == kept_days


def test_export_since_duration_uses_the_gateway_clock(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    for hours_ago in (30, 13, 11):
        record_pair(
            datetime(2026, 11, 29, 12, tzinfo=UTC).replace(hour=0) - timedelta(hours=hours_ago - 12)
        )
    _, out12, _ = run_export(capsysbinary, "--since", "12h")
    _, out1d, _ = run_export(capsysbinary, "--since", "1d")
    _, out7d, _ = run_export(capsysbinary, "--since", "7d")
    assert len(out12.splitlines()) == 2 and len(out1d.splitlines()) == 4
    assert len(out7d.splitlines()) == 6


@pytest.mark.parametrize(
    "value",
    ["", "7", "7w", "0d", "0h", "-1d", "1.5d", "7D", "7 d", "007d", "d", "100000d", "12m", "30s",
     "2026-11-02", "2026-11-02T00:00:00", "2026-11-02T00:00:00+00:00", "2026-11-02 00:00:00Z",
     "2026-13-02T00:00:00Z", "2026-02-30T00:00:00Z", "2026-11-02T25:00:00Z", "yesterday",
     "7d\n", "2026-11-02T00:00:00Z\n", "+7d", "2026-11-02T00:00:00.Z"],
)  # fmt: skip
def test_export_since_rejects_other_forms_with_exit_2(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes], value: str
) -> None:
    record_pair(NOW)
    code, out, _ = run_export(capsysbinary, "--since", value)
    assert code == 2 and out == b""


def test_since_arg_errors_name_the_flag_and_never_the_value() -> None:
    with pytest.raises(CliError) as exc:
        auditexport.since_arg("SECRET\x1b[31m")
    assert exc.value.details["field"] == "--since"
    assert "SECRET" not in exc.value.message


def test_huge_duration_does_not_overflow(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(datetime(2026, 11, 1, tzinfo=UTC))
    assert (
        auditexport.cutoff("99999d", datetime(100, 1, 1, tzinfo=UTC))
        == "0001-01-01T00:00:00.000000000Z"
    )
    code, out, _ = run_export(capsysbinary, "--since", "99999d")
    assert code == 0 and len(out.splitlines()) == 2


def test_export_skips_torn_and_malformed_lines_with_a_stderr_count(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(NOW)
    good = audit_path.read_bytes()
    with audit_path.open("ab") as fh:
        fh.write(b'{"ts": "2026-11-29T12:00:00Z", "actor": "human:x"\n')  # torn
        fh.write(b"not json\n[1]\n\n   \n{}\n")
        fh.write(b'{"ts":"\x1b[31mred"}\n')
    code, out, err = run_export(capsysbinary)
    assert code == 0 and out == good
    assert "warning: 5 lines" in err and "\x1b" not in err


def test_export_never_prints_a_line_that_is_not_a_valid_record(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(NOW)
    base = json.loads(audit_path.read_bytes().splitlines()[0])
    hostile: list[Any] = []

    def variant(**over: Any) -> None:
        row = json.loads(json.dumps(base))
        row.update(over)
        hostile.append(row)

    variant(note="SECRET-TOKEN-sk-abcdefghijklmnopqrstuvwx")  # an extra field carrying text
    variant(actor="human:x\u001b[2J")
    variant(target="relative/path")
    variant(result="deleted")
    variant(attempt_id="at-short")
    variant(stdin_tty="yes")
    variant(recovered="true")
    variant(decision_id=["ok"] * 17)
    variant(inputs={**base["inputs"], "extra": "SECRET"})
    variant(inputs={**base["inputs"], "revision": True})
    variant(ts="yesterday")
    variant(target="/a/\n/b")  # escapes to a printable line, but the target holds a newline
    with audit_path.open("ab") as fh:
        for row in hostile:
            fh.write(json.dumps(row).encode() + b"\n")
        fh.write(json.dumps({**base, "actor": "human:café"}, ensure_ascii=False).encode() + b"\n")
        fh.write(json.dumps(base).encode() + b"\r\n")  # CR is not a printable byte
    _, out, err = run_export(capsysbinary)
    kept = [json.loads(x) for x in out.splitlines()]
    assert len(kept) == 3  # the real pair, and the one variant whose target is merely odd
    assert kept[2]["target"] == "/a/\n/b"
    assert b"SECRET" not in out and b"\x1b" not in out and b"\r" not in out
    assert "SECRET" not in err


@pytest.mark.parametrize(
    "duplicate",
    [
        ("result", '"result": "attempted", '),
        ("ts", '"ts":"2000-01-01T00:00:00Z",'),
        ("actor", '"actor":"human:other",'),
        ("inputs", None),
    ],
)
def test_export_skips_a_record_with_a_duplicate_key(
    audit_path: Path,
    capsysbinary: pytest.CaptureFixture[bytes],
    duplicate: tuple[str, str | None],
) -> None:
    record_pair(NOW)
    good = audit_path.read_bytes()
    line = good.splitlines()[0].decode()
    _name, extra = duplicate
    if extra is None:  # a repeated key inside inputs
        key = next(iter(json.loads(line)["inputs"]))
        value = json.dumps(json.loads(line)["inputs"][key])
        bad = line.replace('"inputs":{', f'"inputs":{{"{key}":{value},', 1)
    else:
        bad = line.replace("{", "{" + extra, 1)
    assert bad != line and len(json.loads(bad)) == len(json.loads(line))
    with audit_path.open("ab") as fh:
        fh.write(bad.encode() + b"\n")
    code, out, err = run_export(capsysbinary)
    assert code == 0 and out == good
    assert "warning: 1 lines" in err


def test_export_closed_stdout_pipe_is_exit_0_without_a_traceback(
    audit_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    record_pair(NOW)
    read_end, write_end = os.pipe()
    os.close(read_end)
    stdout = io.TextIOWrapper(os.fdopen(write_end, "wb"), write_through=False)
    monkeypatch.setattr("sys.stdout", stdout)
    assert cli.main(["export"]) == 0
    assert "Traceback" not in capfd.readouterr().err
    stdout.close()


def test_export_hostile_target_is_escaped_in_the_file_and_printed_as_is(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(NOW, target="/w/‮\x1b[31mé.md")
    _, out, _ = run_export(capsysbinary)
    assert out == audit_path.read_bytes() and out.isascii()
    assert all(0x20 <= b <= 0x7E or b == 0x0A for b in out)


def test_export_secret_bearing_inputs_never_reach_the_output(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SELF_IMPROVE_API_KEY", "sk-ant-api03-SECRETSECRETSECRET")
    record_pair(NOW, actor="human:sk-ant-api03-SECRETSECRETSECRET"[:40])
    _, out, err = run_export(capsysbinary)
    assert b"SECRETSECRET" not in out.replace(b"human:sk-ant-api03-SECRETSECRETSECRET"[:40], b"")
    assert b"SECRETSECRET" not in err.encode()


def test_export_is_read_only(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes], isolated_environment: Path
) -> None:
    record_pair(NOW)
    before = audit_path.read_bytes()
    stat = audit_path.stat()
    run_export(capsysbinary)
    run_export(capsysbinary, "--since", "1d")
    assert audit_path.read_bytes() == before
    assert (audit_path.stat().st_mtime_ns, audit_path.stat().st_mode) == (
        stat.st_mtime_ns, stat.st_mode,
    )  # fmt: skip
    assert not (audit_path.parent / "state.db").exists()


def test_export_refuses_a_symlinked_audit_log(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes], tmp_path: Path
) -> None:
    record_pair(NOW)
    real = tmp_path / "elsewhere.jsonl"
    real.write_bytes(b"x\n")
    audit_path.unlink()
    os.symlink(real, audit_path)
    code, out, _ = run_export(capsysbinary)
    assert code == 20 and out == b""


def test_export_refuses_an_unsafe_state_directory(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(NOW)
    audit_path.parent.chmod(0o755)
    code, out, _ = run_export(capsysbinary)
    assert code == 20 and out == b""


def test_export_reports_an_unsafe_config_as_a_warning_on_stderr_only(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes], isolated_environment: Path
) -> None:
    record_pair(NOW)
    config = isolated_environment / ".config/self-improve/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("{}\n")
    config.chmod(0o666)
    code, out, err = run_export(capsysbinary)
    assert code == 0 and out == audit_path.read_bytes()
    assert "warning: config_unsafe" in err


def test_export_quiet_silences_warnings(
    audit_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    record_pair(NOW)
    audit_path.write_bytes(audit_path.read_bytes() + b"garbage\n")
    code = cli.main(["--quiet", "export"])
    out, err = capsysbinary.readouterr()
    assert code == 0 and err == b"" and out.count(b"\n") == 2


# --- list --attention (the adapter's poll) -----------------------------------------------------


def test_list_attention_and_unresolved_documents_are_golden(
    isolated_environment: Path, capsys: pytest.CaptureFixture[str], golden: Golden
) -> None:
    with store.open_store() as db:
        put(db, "sp-aaaaaaaa", "ready", target_path="/w/a.md", tier="ordinary", labels='["k=v"]')
        put(db, "sp-bbbbbbbb", "failed", reason="claude_session_error",
            updated_at=NOW - timedelta(days=1), created_at=T0 + timedelta(minutes=1))  # fmt: skip
        put(db, "sp-cccccccc", "failed", updated_at=NOW - timedelta(days=9))
        put(db, "sp-dddddddd", "unresolved", created_at=T0 + timedelta(minutes=2))
    for argv, name in (
        (["--attention"], "list_attention.json"),
        (["--state", "unresolved"], "list_unresolved.json"),
    ):
        assert cli.main(["--json", "list", *argv]) == 0
        doc = json.loads(capsys.readouterr().out)
        assert_valid(doc, "cli/list.json")
        golden.check_json(name, doc)
