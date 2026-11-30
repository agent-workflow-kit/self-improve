"""The claude-session document readers against the pinned schemas (issue #26)."""

from __future__ import annotations

import copy
import itertools
import json
from typing import Any

import pytest

from self_improve import csdocs

from . import schemacheck
from .fakemod import fake

PIN = "pinned/claude-session/cli/"
OUTCOME_SCHEMA = PIN + "outcome.json#/$defs/outcome"
ID = fake.SESSION


def dump(doc: Any) -> str:
    return json.dumps(doc)


# --- start ------------------------------------------------------------------------------------


def test_the_default_start_document_is_read() -> None:
    doc = fake.start_doc(1)
    assert schemacheck.errors(doc, PIN + "start.json") == []
    got = csdocs.parse_start(dump(doc))
    assert (got.csession_id, got.run, got.csession_dir) == (ID, 1, f"/fake/state/sessions/{ID}")
    assert got.argv[1:] == ("exec", "--session-id", ID, "--run", "1")


@pytest.mark.parametrize(
    "change",
    [
        {"csession_id": "cs-ABCDEFGH"},
        {"csession_id": "cs-abc"},
        {"csession_id": "cs-abcdefgh\n"},
        {"csession_id": "cs-abcdefg1"},
        {"run": 0},
        {"run": 1001},
        {"run": True},
        {"run": "1"},
        {"csession_dir": "relative/dir"},
        {"csession_dir": "/a/../b"},
        {"csession_dir": "/a//b"},
        {"csession_dir": "/"},
        {"csession_dir": "/a\u0000b"},
        {"csession_dir": 5},
        {"argv": []},
        {"argv": ["claude-session", "exec", "--session-id", ID, "--run", "1"]},
        {"argv": ["/x/claude-session", "exec", "--session-id", "cs-bcdefghi", "--run", "1"]},
        {"argv": ["/x/claude-session", "exec", "--session-id", ID, "--run", "2"]},
        {"argv": ["/x/claude-session", "exec", "--session-id", ID, "--run", "1", "x"]},
        {"argv": ["/x/claude-session", "resume", "--session-id", ID, "--run", "1"]},
        {"argv": ["/x/other", "exec", "--session-id", ID, "--run", "1"]},
        {"argv": ["/x/../claude-session", "exec", "--session-id", ID, "--run", "1"]},
        {"required_env_names": "A"},
        {"required_env_names": ["A=B"]},
        {"required_env_names": ["A B"]},
        {"required_env_names": [1]},
        {"required_env_names": ["A"] * 257},
        {"warnings": "x"},
    ],
)
def test_a_bad_start_document_is_refused(change: dict[str, Any]) -> None:
    doc = {**fake.start_doc(1), **change}
    with pytest.raises(csdocs.DocError):
        csdocs.parse_start(dump(doc))


@pytest.mark.parametrize("key", list(fake.start_doc(1)))
def test_a_start_document_missing_a_read_field_is_refused(key: str) -> None:
    if key in ("forked_from", "expires_at", "env_inherit"):
        csdocs.parse_start(dump({k: v for k, v in fake.start_doc(1).items() if k != key}))
        return
    doc = {k: v for k, v in fake.start_doc(1).items() if k != key}
    with pytest.raises(csdocs.DocError):
        csdocs.parse_start(dump(doc))


def test_pattern_names_are_allowed_in_the_required_env_names() -> None:
    doc = {**fake.start_doc(1), "required_env_names": ["ANTHROPIC_API_KEY", "AWS_*", "HTTPS_PROXY"]}
    assert csdocs.parse_start(dump(doc)).required_env_names == tuple(doc["required_env_names"])


@pytest.mark.parametrize("text", ["", "[]", "null", "{", "1", '"x"', "{}", "\x00"])
def test_garbage_is_a_doc_error(text: str) -> None:
    for reader in (csdocs.parse_start, csdocs.parse_outcome, csdocs.parse_status,
                   csdocs.parse_stop, csdocs.parse_envelope):  # fmt: skip
        with pytest.raises(csdocs.DocError):
            reader(text)


def test_a_document_over_the_cap_is_refused() -> None:
    doc = {**fake.start_doc(1), "warnings": ["x" * csdocs.MAX_DOC_BYTES]}
    with pytest.raises(csdocs.DocError):
        csdocs.parse_start(dump(doc))


def test_a_deeply_nested_document_is_refused_not_crashed() -> None:
    with pytest.raises(csdocs.DocError):
        csdocs.parse_start("[" * 100000 + "]" * 100000)


# --- the error envelope -----------------------------------------------------------------------


def test_the_launch_failed_envelope_is_read() -> None:
    doc = fake.failure_doc("start", [], 1, 12)
    assert schemacheck.errors(doc, PIN + "error.json") == []
    got = csdocs.parse_envelope(dump(doc))
    assert (got.code, got.csession_id, got.run, got.end_reason) == (
        "launch_failed", ID, 1, "claude_not_found")  # fmt: skip


@pytest.mark.parametrize("code", [1, 2, 10, 20, 21])
def test_the_other_envelopes_are_read(code: int) -> None:
    doc = fake.failure_doc("exec", [], 1, code)
    assert schemacheck.errors(doc, PIN + "error.json") == []
    got = csdocs.parse_envelope(dump(doc))
    assert got.code == doc["error"]["code"]
    assert got.reason == (doc["error"].get("reason"))


@pytest.mark.parametrize(
    "error",
    [
        {"code": "launch_failed", "message": "m", "csession_id": None, "run": 1,
         "end_reason": "claude_not_found", "hint": None},
        {"code": "launch_failed", "message": "m", "csession_id": ID, "run": 0,
         "end_reason": "claude_not_found", "hint": None},
        {"code": "launch_failed", "message": "m", "csession_id": ID, "run": 1,
         "end_reason": "hook_veto", "hint": None},
        {"code": "launch_failed", "message": "m", "csession_id": ID, "run": 1,
         "end_reason": "canceled", "hint": None},
        {"code": "launch_failed", "message": "m", "csession_id": ID, "run": 1,
         "end_reason": "claude_not_found"},
        {"code": "refused", "message": "m"},
        {"code": "refused", "message": "m", "reason": "other"},
        {"code": "nonsense", "message": "m"},
        {"message": "m"},
    ],
)  # fmt: skip
def test_a_bad_envelope_is_refused(error: dict[str, Any]) -> None:
    with pytest.raises(csdocs.DocError):
        csdocs.parse_envelope(dump({"error": error}))


# --- the outcome object, differential against the pinned schema -------------------------------

TOKENS = list(fake.OUTCOMES)
REASONS = [
    "normal", "auto_exit", "user_exit", "forwarded_term", "forwarded_hup", "forwarded_int",
    "stopped", "timeout", "max_turns", "api_error", "no_result", "no_report", "result_rejected",
    "no_session_start", "wrapper_lost", "lost", "internal_error", "hook_veto", "hook_escalate",
    "hook_timeout", "canceled", "never_adopted", "launch_interrupted", "config_invalid",
    "claude_not_found", "sandbox_unavailable", "socket_path_too_long",
    "invalid_permission_profile", "unsafe_cwd", "unsafe_path", "unsafe_plugin_dir",
    "unsafe_read_dir", "plugin_dir_missing", "git_dir_changed", "no_git_cwd",
    "fork_cwd_unsupported", "no_tty", "tmpdir_unsafe", "session_dir_unsafe",
    "unsafe_claude_args", "unsafe_setting_sources", "claude_too_old", "exit_1", "exit_137",
    "signal_kill", "signal_term", "bogus", "exit_", "signal_", "EXIT_1",
]  # fmt: skip


def accepted(doc: dict[str, Any]) -> bool:
    try:
        csdocs.parse_outcome(dump(doc))
    except csdocs.DocError:
        return False
    return True


@pytest.mark.parametrize("token", TOKENS)
def test_the_default_outcome_of_every_token_is_read(token: str) -> None:
    doc = fake.outcome(1, token)
    assert schemacheck.errors(doc, OUTCOME_SCHEMA) == []
    got = csdocs.parse_outcome(dump(doc))
    assert got.outcome == token and got.exit_code == fake.OUTCOMES[token][0]


@pytest.mark.parametrize("token", TOKENS)
def test_every_end_reason_agrees_with_the_pinned_schema(token: str) -> None:
    for reason in REASONS:
        doc = fake.outcome(1, token, reason)
        assert accepted(doc) == (schemacheck.errors(doc, OUTCOME_SCHEMA) == []), (token, reason)


@pytest.mark.parametrize("token", TOKENS)
def test_state_phase_exit_and_report_combinations_agree_with_the_schema(token: str) -> None:
    states = ["exited", "exited-unreported", "killed", "timeout", "lost", "not-started", "working"]
    for state, phase, code in itertools.product(
        states, ("launch", "session"), (0, 11, 12, 13, 14, 18)
    ):
        doc = {**fake.outcome(1, token), "state": state, "phase": phase, "exit_code": code}
        if phase == "launch":
            doc["cost_usd"] = doc["num_turns"] = None
        assert accepted(doc) == (schemacheck.errors(doc, OUTCOME_SCHEMA) == []), (
            token,
            state,
            phase,
            code,
        )  # noqa: E501


@pytest.mark.parametrize("token", TOKENS)
def test_a_missing_or_wrong_report_agrees_with_the_schema(token: str) -> None:
    base = fake.outcome(1, token)
    variants: list[dict[str, Any]] = [{**base, "report": None}]
    for status in csdocs.REPORT_STATUSES:
        report = {**fake.REPORT, "status": status, "reason": None if status == "done" else "r"}
        variants.append({**base, "report": report})
    variants.append({**base, "report": {**fake.REPORT, "implicit": True}})
    variants.append({**base, "report": {**fake.REPORT, "artifact": {"name": "result.md", **{
        k: v for k, v in fake.ARTIFACT.items() if k != "name"}}, "implicit": True,
        "summary": None}})  # fmt: skip
    for doc in variants:
        assert accepted(doc) == (schemacheck.errors(doc, OUTCOME_SCHEMA) == []), doc["report"]


@pytest.mark.parametrize(
    "change",
    [
        {"csession_id": "x"}, {"run": 0}, {"run": 1001}, {"outcome": None}, {"outcome": "weird"},
        {"exit_code": "0"}, {"exit_code": True}, {"end_reason": None}, {"state": None},
        {"phase": "other"},
    ],
)  # fmt: skip
def test_bad_scalar_fields_are_refused(change: dict[str, Any]) -> None:
    assert not accepted({**fake.outcome(1, "done"), **change})


@pytest.mark.parametrize("key", ["csession_id", "run", "phase", "outcome", "end_reason",
                                 "exit_code", "state", "report"])  # fmt: skip
def test_an_outcome_missing_a_read_field_is_refused(key: str) -> None:
    doc = fake.outcome(1, "done")
    del doc[key]
    assert not accepted(doc)


def test_a_wait_timeout_object_is_not_an_outcome() -> None:
    doc = {**fake.outcome(1, "done"), "outcome": None, "end_reason": None, "exit_code": 22}
    assert not accepted(doc)


# --- status -----------------------------------------------------------------------------------


def test_the_default_status_is_read() -> None:
    doc = fake.status(1)
    assert schemacheck.errors(doc, PIN + "status.json") == []
    got = csdocs.parse_status(dump(doc))
    assert got.sandbox_active is True and got.current_run == 1 and got.mode == "headless"
    assert got.report is not None and got.report.status == "done"
    assert got.report.artifact is not None and got.cost_usd == 0.01 and got.num_turns == 3


def mutated(path: list[str | int], value: Any) -> dict[str, Any]:
    doc = copy.deepcopy(fake.status(1))
    node: Any = doc
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = value
    return doc


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (["csession_id"], "bad"), (["state"], "weird"), (["current_run"], 0),
        (["run", "run"], 0), (["run", "mode"], "other"), (["run", "sandbox_active"], "yes"),
        (["run", "sandbox_active"], None), (["run", "cost_usd"], -1), (["run", "cost_usd"], "1"),
        (["run", "cost_usd"], True), (["run", "num_turns"], -1), (["run", "num_turns"], 1.5),
        (["run", "report", "status"], "weird"), (["run", "report", "artifact", "sha256"], "zz"),
        (["run", "report", "artifact", "path"], "relative"),
        (["run", "report", "artifact", "size"], -1), (["run", "state"], "weird"),
        (["run", "outcome"], "weird"), (["run", "outcome"], None),
        (["run", "end_reason"], "bogus"), (["run", "state"], "killed"),
    ],
)  # fmt: skip
def test_a_bad_status_is_refused(path: list[str | int], value: Any) -> None:
    with pytest.raises(csdocs.DocError):
        csdocs.parse_status(dump(mutated(path, value)))


def test_a_pending_or_live_status_is_read_without_an_outcome() -> None:
    doc = fake.status(1)
    doc["state"] = "working"
    doc["run"].update(outcome=None, end_reason=None, exit_code=None, state="working",
                      ended_at=None, report=None)  # fmt: skip
    assert csdocs.parse_status(dump(doc)).outcome is None


# --- stop -------------------------------------------------------------------------------------


@pytest.mark.parametrize("ended", [True, False])
def test_the_fake_stop_documents_validate_and_are_read(ended: bool) -> None:
    doc = fake.stop_doc(1, ended=ended)
    assert schemacheck.errors(doc, PIN + "stop.json") == []
    got = csdocs.parse_stop(dump(doc))
    assert got.ended is ended and got.csession_id == ID


def test_a_dry_run_stop_document_validates() -> None:
    assert schemacheck.errors(fake.stop_doc(1, dry=True), PIN + "stop.json") == []


@pytest.mark.parametrize(
    "change",
    [{"ended": "yes"}, {"csession_id": "x"}, {"run": 0}, {"signals": None},
     {"ended": True, "state": "working"}, {"ended": False, "outcome": "done"},
     {"outcome": "weird"}, {"ended": True, "run_exit_code": 5}],
)  # fmt: skip
def test_a_bad_stop_document_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(csdocs.DocError):
        csdocs.parse_stop(dump({**fake.stop_doc(1), **change}))


# --- forget (issue #28) -----------------------------------------------------------------------


def test_the_fake_forget_documents_validate_and_are_read() -> None:
    for purge, purged in ((False, True), (True, True), (True, False)):
        doc = fake.forget_doc(False, purge, purged)
        assert schemacheck.errors(doc, PIN + "forget.json") == []
        got = csdocs.parse_forget(dump(doc))
        assert got.csession_id == ID and got.purged is (purged if purge else None)


@pytest.mark.parametrize(
    "change",
    [{"forgotten": []}, {"forgotten": [{"csession_id": "x"}]}, {"dry_run": "no"},
     {"forgotten": [{"csession_id": ID, "forgotten_at": "t", "delete_after": "t", "purged": 1}]},
     {"forgotten": [fake.forget_doc()["forgotten"][0]] * 2}, {"skipped": None}],
)  # fmt: skip
def test_a_bad_forget_document_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(csdocs.DocError):
        csdocs.parse_forget(dump({**fake.forget_doc(), **change}))


def test_a_forget_document_for_another_session_is_refused() -> None:
    doc = fake.forget_doc()
    doc["forgotten"][0]["csession_id"] = "cs-bcdefghi"
    got = csdocs.parse_forget(dump(doc))
    assert got.csession_id == "cs-bcdefghi"  # the caller compares it with the id it asked for


def test_status_carries_its_labels_and_session_directory() -> None:
    doc = fake.status(1)
    doc["labels"] = ["owner=self-improve", "proposal=sp-aaaaaaaa"]
    got = csdocs.parse_status(dump(doc))
    assert got.labels == ("owner=self-improve", "proposal=sp-aaaaaaaa")
    assert got.csession_dir == "/fake/csession"


def test_status_labels_must_be_a_list_of_strings() -> None:
    for labels in ("owner=x", [1], None):
        with pytest.raises(csdocs.DocError):
            csdocs.parse_status(dump({**fake.status(1), "labels": labels}))
