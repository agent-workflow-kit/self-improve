"""The fake claude-session and session-audit: valid by default, scriptable to fail per step."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway

from .fakes import FakeScript
from .schemacheck import errors

CS = "claude-session"
SA = "session-audit"
PIN = "pinned/claude-session/cli/"
EXEC_ARGV = ["exec", "--session-id", "cs-abcdefgh", "--run", "1", "--json"]
RESUME_DRY = ["resume", "cs-abcdefgh", "--dry-run", "--json"]
EXEC_DRY = ["exec", "--session-id", "cs-abcdefgh", "--dry-run", "--json"]

# (tool, step, argv, schema the printed document must satisfy)
DOCUMENT_STEPS = [
    (CS, "start", ["start", "--json"], PIN + "start.json"),
    (CS, "start_dry_run", ["start", "--dry-run", "--json"], PIN + "exec-dry-run.json"),
    (CS, "exec", EXEC_ARGV, PIN + "outcome.json#/$defs/outcome"),
    (CS, "exec_dry_run", EXEC_DRY, PIN + "exec-dry-run.json"),
    (CS, "status", ["status", "cs-abcdefgh", "--json"], PIN + "status.json"),
    (CS, "resume", ["resume", "cs-abcdefgh", "--json"], PIN + "resume.json"),
    (CS, "resume_dry_run", RESUME_DRY, PIN + "exec-dry-run.json"),
    (CS, "stop", ["stop", "cs-abcdefgh", "--grace", "5s", "--json"], PIN + "stop.json"),
    (CS, "forget", ["forget", "cs-abcdefgh", "--purge", "--json"], PIN + "forget.json"),
    (CS, "forget", ["forget", "cs-abcdefgh", "--json"], PIN + "forget.json"),
    (CS, "forget", ["forget", "cs-abcdefgh", "--purge", "--dry-run", "--json"],
     PIN + "forget.json"),
    (SA, "retro_list", ["retro", "list", "--json"], "pinned/retro-list.json"),
    (SA, "retro_show", ["retro", "show", "ra-abcdefgh", "--json"], "pinned/retro-show.json"),
]  # fmt: skip
PLAIN_STEPS = [
    (CS, "forget", ["forget", "cs-abcdefgh", "--purge", "--json"]),
]
ENVELOPE = PIN + "error.json"
SA_ENVELOPE = "pinned/session-audit-defs.json#/$defs/error"
OUTCOME = PIN + "outcome.json#/$defs/outcome"
SESSION_ID = "cs-abcdefgh"
OUTCOME_EXITS = {"done": 0, "blocked": 13, "needs-input": 13, "failed": 18,
                 "exited-unreported": 14, "killed": 15, "timeout": 16, "lost": 17,
                 "not-started": 12, "vetoed": 11, "escalated": 13}  # fmt: skip


def call(fakebin: Path, tool: str, argv: list[str], stdin: str | None = None) -> gateway.CallResult:
    return gateway.run([str(fakebin / tool), *argv], timeout=30, stdin=stdin)


def doc_of(result: gateway.CallResult) -> Any:
    return json.loads(result.stdout)


@pytest.mark.parametrize(("tool", "step", "argv", "schema"), DOCUMENT_STEPS)
def test_default_document_validates_against_the_pinned_schema(
    fake_script: FakeScript, fakebin: Path, tool: str, step: str, argv: list[str], schema: str
) -> None:
    r = call(fakebin, tool, argv)
    assert r.ok, r.stderr
    assert errors(doc_of(r), schema) == []
    assert [c["step"] for c in fake_script.calls()] == [step]


@pytest.mark.parametrize(("tool", "step", "argv", "schema"), DOCUMENT_STEPS)
def test_a_scripted_failure_prints_a_valid_failure_document_and_stderr(
    fake_script: FakeScript, fakebin: Path, tool: str, step: str, argv: list[str], schema: str
) -> None:
    fake_script.fail(tool, step, code=1, stderr="boom")
    r = call(fakebin, tool, argv)
    assert (r.returncode, r.stderr) == (1, "boom")
    if tool == SA:
        assert errors(doc_of(r)["error"], SA_ENVELOPE) == []
    else:
        assert errors(doc_of(r), ENVELOPE) == []


@pytest.mark.parametrize("code", [1, 2, 10, 20, 21])
@pytest.mark.parametrize("step", ["start", "exec", "resume", "status"])
def test_envelope_exits_print_the_error_envelope(
    fake_script: FakeScript, fakebin: Path, step: str, code: int
) -> None:
    argv = {
        "start": ["start", "--json"],
        "exec": EXEC_ARGV,
        "status": ["status", SESSION_ID, "--json"],
        "resume": ["resume", SESSION_ID, "--json"],
    }[step]
    fake_script.fail(CS, step, code=code)
    r = call(fakebin, CS, argv)
    assert r.returncode == code
    assert errors(doc_of(r), ENVELOPE) == []


def test_a_failed_start_prints_launch_failed_and_writes_the_outcome_file(
    fake_script: FakeScript, fakebin: Path, tmp_path: Path
) -> None:
    out = tmp_path / "outcome.json"
    fake_script.fail(CS, "start", code=12)
    r = call(fakebin, CS, ["start", "--json", "--outcome-file", str(out)])
    err = doc_of(r)
    assert r.returncode == 12 and errors(err, ENVELOPE) == []
    assert err["error"]["code"] == "launch_failed" and err["error"]["csession_id"] == SESSION_ID
    assert errors(json.loads(out.read_text()), OUTCOME) == []


@pytest.mark.parametrize("code", [11, 12, 13, 14, 15, 16, 17, 18])
@pytest.mark.parametrize("step", ["exec", "resume"])
def test_exec_and_resume_failures_print_and_write_a_valid_outcome(
    fake_script: FakeScript, fakebin: Path, tmp_path: Path, step: str, code: int
) -> None:
    out = tmp_path / "outcome.json"
    fake_script.fail(CS, step, code=code)
    argv = EXEC_ARGV if step == "exec" else ["resume", SESSION_ID, "--json"]
    r = call(fakebin, CS, [*argv, "--outcome-file", str(out)])
    doc = doc_of(r)
    assert r.returncode == code and doc["exit_code"] == code
    assert errors(doc, OUTCOME) == []
    assert json.loads(out.read_text()) == doc


@pytest.mark.parametrize("step", ["start_dry_run", "exec_dry_run", "resume_dry_run"])
@pytest.mark.parametrize("code", [12, 20])
def test_dry_run_failures_print_the_plan_with_the_reason(
    fake_script: FakeScript, fakebin: Path, step: str, code: int
) -> None:
    argv = {"start_dry_run": ["start", "--dry-run", "--json"], "exec_dry_run": EXEC_DRY,
            "resume_dry_run": RESUME_DRY}[step]  # fmt: skip
    fake_script.fail(CS, step, code=code)
    plan = doc_of(call(fakebin, CS, argv))
    assert errors(plan, PIN + "exec-dry-run.json") == []
    assert (plan["would_refuse"] if code == 20 else plan["would_fail"]) is not None


def test_stop_and_forget_failures_print_their_objects(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.fail(CS, "stop", code=12)
    stop = doc_of(call(fakebin, CS, ["stop", SESSION_ID, "--json"]))
    assert stop["ended"] is False and stop["outcome"] is None
    fake_script.fail(CS, "forget", code=12)
    forget = doc_of(call(fakebin, CS, ["forget", SESSION_ID, "--purge", "--json"]))
    assert forget["forgotten"][0]["purged"] is False
    assert errors(forget, PIN + "forget.json") == []


def test_forget_of_a_forgotten_session_exits_10_with_the_not_found_envelope(
    fake_script: FakeScript, fakebin: Path
) -> None:
    """claude-session cs-interface (forget): a retry after ``purged: false`` exits 10."""
    fake_script.fail(CS, "forget", code=10)
    r = call(fakebin, CS, ["forget", SESSION_ID, "--purge", "--json"])
    assert r.returncode == 10 and errors(doc_of(r), ENVELOPE) == []
    assert doc_of(r)["error"]["code"] == "not_found"


@pytest.mark.parametrize(("tool", "step", "argv"), PLAIN_STEPS)
def test_stop_and_forget_succeed_and_can_fail(
    fake_script: FakeScript, fakebin: Path, tool: str, step: str, argv: list[str]
) -> None:
    r = call(fakebin, tool, argv)
    assert r.ok and doc_of(r)["dry_run"] is False
    fake_script.fail(tool, step, code=1)
    assert call(fakebin, tool, argv).returncode == 1


@pytest.mark.parametrize(("tool", "step", "argv"), PLAIN_STEPS)
def test_stop_and_forget_accept_dry_run(
    fake_script: FakeScript, fakebin: Path, tool: str, step: str, argv: list[str]
) -> None:
    r = call(fakebin, tool, [*argv, "--dry-run"])
    assert r.ok and doc_of(r)["dry_run"] is True


def test_the_stop_and_forget_defaults_follow_the_real_schemas(
    fake_script: FakeScript, fakebin: Path
) -> None:
    stop = doc_of(call(fakebin, CS, ["stop", SESSION_ID, "--json"]))
    assert (stop["ended"], stop["state"], stop["outcome"], stop["run_exit_code"]) == (
        True, "exited", "done", 0,
    )  # fmt: skip
    assert stop["signals"] == []
    forget = doc_of(call(fakebin, CS, ["forget", SESSION_ID, "--purge", "--json"]))
    assert forget["skipped"] == [] and forget["forgotten"][0]["purged"] is True
    plain = doc_of(call(fakebin, CS, ["forget", SESSION_ID, "--json"]))
    assert "purged" not in plain["forgotten"][0]


@pytest.mark.parametrize(
    ("variant", "fields"),
    [
        ("live", {"already_final": False, "canceled": False, "recorded_by_stop": False,
                  "outcome": "killed", "end_reason": "stopped", "run_exit_code": 15}),
        ("live_reported", {"already_final": False, "canceled": False, "recorded_by_stop": False,
                           "outcome": "done", "end_reason": "stopped", "run_exit_code": 0}),
        ("canceled", {"already_final": False, "canceled": True, "recorded_by_stop": False,
                      "outcome": "not-started", "end_reason": "canceled", "run_exit_code": 12}),
        ("orphan", {"already_final": False, "canceled": False, "recorded_by_stop": True,
                    "outcome": "lost", "run_exit_code": 17}),
    ],
)  # fmt: skip
def test_the_stop_variants_follow_the_real_stopper(
    fake_script: FakeScript, fakebin: Path, variant: str, fields: dict[str, Any]
) -> None:
    fake_script.script(CS, "stop", {"variant": variant})
    r = call(fakebin, CS, ["stop", SESSION_ID, "--grace", "5s", "--json"])
    doc = doc_of(r)
    assert r.ok and errors(doc, PIN + "stop.json") == []
    assert {k: doc[k] for k in fields} == fields and doc["ended"] is True
    assert bool(doc["signals"]) is (variant != "canceled")
    if variant == "orphan":
        assert [s["role"] for s in doc["signals"]] == ["child"]


def test_status_labels_are_what_the_last_start_set_sorted_with_the_kind(
    fake_script: FakeScript, fakebin: Path
) -> None:
    argv = ["status", SESSION_ID, "--json"]
    assert doc_of(call(fakebin, CS, argv))["labels"] == ["kind=improve"]
    start = ["start", "--label", "owner=self-improve", "--label", "proposal=sp-aaaaaaaa",
             "--label", "retro=ra-abcdefgh", "--json"]  # fmt: skip
    call(fakebin, CS, start)
    doc = doc_of(call(fakebin, CS, argv))
    assert doc["labels"] == [
        "kind=improve",
        "owner=self-improve",
        "proposal=sp-aaaaaaaa",
        "retro=ra-abcdefgh",
    ]
    assert errors(doc, PIN + "status.json") == []


def test_version_steps(fake_script: FakeScript, fakebin: Path) -> None:
    assert call(fakebin, CS, ["--version"]).stdout == "claude-session 0.45.2\n"
    assert call(fakebin, SA, ["--version"]).stdout.startswith("session-audit ")
    fake_script.fail(CS, "version", code=3)
    assert call(fakebin, CS, ["--version"]).returncode == 3
    fake_script.script(CS, "version", {"raw": "claude-session 9.9.9\n"})
    assert call(fakebin, CS, ["--version"]).stdout == "claude-session 9.9.9\n"


def test_a_scripted_outcome_keeps_the_exit_code_and_document_consistent(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.outcome("exec", "failed", message="x")
    r = call(fakebin, CS, EXEC_ARGV)
    assert r.returncode == 18 and doc_of(r)["outcome"] == "failed"
    assert errors(doc_of(r), OUTCOME) == []


@pytest.mark.parametrize("token", sorted(OUTCOME_EXITS))
def test_every_outcome_token_yields_a_valid_outcome(
    fake_script: FakeScript, fakebin: Path, token: str
) -> None:
    fake_script.outcome("resume", token)
    r = call(fakebin, CS, ["resume", SESSION_ID, "--json"])
    assert r.returncode == OUTCOME_EXITS[token]
    assert errors(doc_of(r), OUTCOME) == []


def test_a_contradictory_script_is_refused(fake_script: FakeScript, fakebin: Path) -> None:
    fake_script.script(
        CS, "exec", {"exit": 13, "doc": {"outcome": "failed", "end_reason": "x", "exit_code": 13}}
    )
    r = call(fakebin, CS, EXEC_ARGV)
    assert r.returncode == 99 and r.stdout == ""
    fake_script.script(CS, "exec", {"outcome": "failed", "exit": 13})
    assert call(fakebin, CS, EXEC_ARGV).returncode == 99


def test_doc_overrides_merge_deeply(fake_script: FakeScript, fakebin: Path) -> None:
    fake_script.script(CS, "status", {"doc": {"run": {"report": {"status": "blocked"}}}})
    d = doc_of(call(fakebin, CS, ["status", "cs-abcdefgh", "--json"]))
    assert d["run"]["report"]["status"] == "blocked"
    assert d["run"]["report"]["implicit"] is False
    assert d["state"] == "exited"


def test_a_list_of_specs_is_consumed_one_per_call_and_the_last_repeats(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.script(CS, "status", {"doc": {"state": "working"}}, {"exit": 1, "stderr": "gone"})
    argv = ["status", "cs-abcdefgh", "--json"]
    codes = [call(fakebin, CS, argv).returncode for _ in range(3)]
    assert codes == [0, 1, 1]


def test_raw_output_replaces_the_document(fake_script: FakeScript, fakebin: Path) -> None:
    fake_script.script(SA, "retro_list", {"raw": "not json"})
    assert call(fakebin, SA, ["retro", "list", "--json"]).stdout == "not json"


def test_the_pinned_schemas_reject_a_broken_document(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.script(CS, "start", {"doc": {"csession_id": "nope"}})
    r = call(fakebin, CS, ["start", "--json"])
    assert errors(doc_of(r), PIN + "start.json")


def test_calls_are_logged_with_argv_and_stdin(fake_script: FakeScript, fakebin: Path) -> None:
    call(fakebin, CS, ["start", "--json", "--label", "k=v"], stdin="prompt text")
    (row,) = fake_script.calls(CS)
    assert row["argv"] == ["start", "--json", "--label", "k=v"] and row["stdin"] == "prompt text"
    assert fake_script.calls(SA) == []


def test_exec_writes_the_outcome_file(
    fake_script: FakeScript, fakebin: Path, tmp_path: Path
) -> None:
    out = tmp_path / "outcome.json"
    argv = [
        "exec",
        "--session-id",
        "cs-abcdefgh",
        "--run",
        "1",
        "--outcome-file",
        str(out),
        "--json",
    ]
    assert call(fakebin, CS, argv).ok
    assert errors(json.loads(out.read_text()), PIN + "outcome.json#/$defs/outcome") == []


def test_unknown_commands_exit_2(fake_script: FakeScript, fakebin: Path) -> None:
    assert call(fakebin, CS, ["frobnicate"]).returncode == 2
    assert call(fakebin, SA, ["retro", "frobnicate"]).returncode == 2


def test_start_argv_points_back_at_the_fake(fake_script: FakeScript, fakebin: Path) -> None:
    argv0 = doc_of(call(fakebin, CS, ["start", "--json"]))["argv"][0]
    assert Path(argv0) == (fakebin / CS).resolve()


def test_version_with_a_raw_override_prints_only_the_raw_text(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.script(CS, "version", {"raw": "x\n"})
    assert call(fakebin, CS, ["--version"]).stdout == "x\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["start"],
        ["resume", SESSION_ID],
        ["exec", "--session-id", SESSION_ID],
        ["exec", "--run", "1", "--json"],
        ["exec", "--session-id", SESSION_ID, "--label", "k=v", "--json"],
        ["exec", "--session-id", SESSION_ID, "--run", "0", "--json"],
        ["status", "--json"],
        ["stop", "--json"],
        ["forget", "--json"],
        ["forget", "--purge"],
        ["status", "cs-abc", "--json"],
        ["resume", "cs", "--json"],
        ["start", "--json", "--bogus"],
        ["status", SESSION_ID, "--json", "--grace", "5s"],
        ["resume", SESSION_ID, "--json", "--reset", "nope"],  # not a RESETTABLE setting
        ["resume", SESSION_ID, "--json", "--reset", "kind"],
        ["resume", SESSION_ID, "--json", "--reset", "model", "--model", "m1"],
        ["resume", SESSION_ID, "--json", "--reset", "tools", "--tools", "Read"],
        ["resume", SESSION_ID, "--json", "--reset", "auto-exit", "--no-auto-exit"],
        ["start", "--json", "--reset", "model"],  # --reset needs --resume
        ["start", "--json", "--fork"],
        ["start", "--json", "--allow-tainted"],
        ["start", "--json", "--override-escalation"],
    ],
)
def test_the_real_grammar_is_enforced_with_a_usage_envelope(
    fake_script: FakeScript, fakebin: Path, argv: list[str]
) -> None:
    r = call(fakebin, CS, argv)
    assert r.returncode == 2
    if "--json" in argv:
        assert errors(doc_of(r), ENVELOPE) == []
        assert doc_of(r)["error"]["code"] == "usage"
    assert "bogus" not in r.stderr + r.stdout


def test_a_rejected_call_is_logged_and_never_echoed(fake_script: FakeScript, fakebin: Path) -> None:
    r = call(fakebin, CS, ["start", "--secret-flag-text"])
    assert r.returncode == 2 and "secret-flag-text" not in r.stderr + r.stdout
    (row,) = fake_script.calls(CS)
    assert row["step"] == "rejected" and row["argv"] == ["start", "--secret-flag-text"]


def test_unknown_session_exits_10_when_scripted(fake_script: FakeScript, fakebin: Path) -> None:
    fake_script.fail(CS, "status", code=10)
    r = call(fakebin, CS, ["status", SESSION_ID, "--json"])
    assert r.returncode == 10 and doc_of(r)["error"]["code"] == "not_found"


def test_retro_list_echoes_the_configured_retros_and_honors_filters(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.retros("ra-aaaaaaaa", "ra-bbbbbbbb", "ra-cccccccc")
    listed = doc_of(call(fakebin, SA, ["retro", "list", "--json", "--limit", "2"]))
    assert [r["id"] for r in listed["retros"]] == ["ra-aaaaaaaa", "ra-bbbbbbbb"]
    assert listed["truncated"] is True
    assert errors(listed, "pinned/retro-list.json") == []
    assert all(r["attempt"] == 1 and r["mode"] == "headless" for r in listed["retros"])
    none = doc_of(call(fakebin, SA, ["retro", "list", "--json", "--state", "failed"]))
    assert none["retros"] == []
    none = doc_of(call(fakebin, SA, ["retro", "list", "--json", "--session", "s1"]))
    assert none["retros"] == []


def test_a_non_numeric_limit_is_a_usage_error_that_never_echoes_it(
    fake_script: FakeScript, fakebin: Path
) -> None:
    r = call(fakebin, SA, ["retro", "list", "--json", "--limit", "SECRETabc"])
    assert r.returncode == 2
    assert doc_of(r)["error"]["code"] == "usage"
    assert "SECRETabc" not in r.stdout + r.stderr
    assert "Traceback" not in r.stderr
    assert fake_script.calls(SA)[-1]["step"] == "rejected"


def test_retro_show_of_an_unconfigured_id_is_not_found(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.retros("ra-aaaaaaaa")
    ok = call(fakebin, SA, ["retro", "show", "ra-aaaaaaaa", "--json"])
    assert ok.ok and doc_of(ok)["id"] == "ra-aaaaaaaa"
    r = call(fakebin, SA, ["retro", "show", "ra-bbbbbbbb", "--json"])
    assert r.returncode == 10
    assert errors(doc_of(r)["error"], SA_ENVELOPE) == []
    assert doc_of(r)["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "argv", [["retro", "show", "--json"], ["retro", "show", "bad", "--json"], ["retro", "list"]]
)
def test_session_audit_usage_errors_print_the_usage_envelope(
    fake_script: FakeScript, fakebin: Path, argv: list[str]
) -> None:
    r = call(fakebin, SA, argv)
    assert r.returncode == 2
    if "--json" in argv:
        assert doc_of(r)["error"]["code"] == "usage"
        assert errors(doc_of(r)["error"], SA_ENVELOPE) == []
    assert fake_script.calls(SA)[-1]["step"] == "rejected"


@pytest.mark.parametrize("setting", ["model", "tools", "timeout", "max-turns", "implicit-done"])
def test_a_reset_of_a_resettable_setting_is_accepted_on_resume(
    fake_script: FakeScript, fakebin: Path, setting: str
) -> None:
    r = call(fakebin, CS, ["resume", SESSION_ID, "--json", "--reset", setting])
    assert r.returncode == 0, r.stderr
