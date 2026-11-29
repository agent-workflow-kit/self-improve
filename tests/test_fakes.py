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

# (tool, step, argv, schema the printed document must satisfy)
DOCUMENT_STEPS = [
    (CS, "start", ["start", "--json"], PIN + "start.json"),
    (CS, "start_dry_run", ["start", "--dry-run", "--json"], PIN + "exec-dry-run.json"),
    (CS, "exec", EXEC_ARGV, PIN + "outcome.json#/$defs/outcome"),
    (CS, "exec_dry_run", ["exec", "--dry-run", "--json"], PIN + "exec-dry-run.json"),
    (CS, "status", ["status", "cs-abcdefgh", "--json"], PIN + "status.json"),
    (CS, "resume", ["resume", "cs-abcdefgh", "--json"], PIN + "resume.json"),
    (CS, "resume_dry_run", RESUME_DRY, PIN + "exec-dry-run.json"),
    (SA, "retro_list", ["retro", "list", "--json"], "pinned/retro-list.json"),
    (SA, "retro_show", ["retro", "show", "ra-abcdefgh", "--json"], "pinned/retro-show.json"),
]  # fmt: skip
# Steps that print no pinned document: stop and forget print a minimal object.
PLAIN_STEPS = [
    (CS, "stop", ["stop", "cs-abcdefgh", "--grace", "5s", "--json"]),
    (CS, "forget", ["forget", "cs-abcdefgh", "--purge", "--json"]),
]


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
def test_a_scripted_failure_exits_nonzero_with_stderr_and_no_document(
    fake_script: FakeScript, fakebin: Path, tool: str, step: str, argv: list[str], schema: str
) -> None:
    fake_script.fail(tool, step, code=12, stderr="boom")
    r = call(fakebin, tool, argv)
    assert (r.returncode, r.stderr, r.stdout) == (12, "boom", "")


@pytest.mark.parametrize(("tool", "step", "argv"), PLAIN_STEPS)
def test_stop_and_forget_succeed_and_can_fail(
    fake_script: FakeScript, fakebin: Path, tool: str, step: str, argv: list[str]
) -> None:
    assert call(fakebin, tool, argv).ok
    fake_script.fail(tool, step, code=1)
    assert call(fakebin, tool, argv).returncode == 1


def test_version_steps(fake_script: FakeScript, fakebin: Path) -> None:
    assert call(fakebin, CS, ["--version"]).stdout.startswith("claude-session ")
    assert call(fakebin, SA, ["--version"]).stdout.startswith("session-audit ")
    fake_script.fail(CS, "version", code=3)
    assert call(fakebin, CS, ["--version"]).returncode == 3


def test_a_failure_document_can_be_scripted_with_a_nonzero_exit(
    fake_script: FakeScript, fakebin: Path
) -> None:
    fake_script.script(
        CS, "exec", {"exit": 13, "doc": {"outcome": "failed", "end_reason": "x", "exit_code": 13}}
    )
    r = call(fakebin, CS, ["exec", "--session-id", "cs-abcdefgh", "--run", "1", "--json"])
    assert r.returncode == 13 and doc_of(r)["outcome"] == "failed"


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
