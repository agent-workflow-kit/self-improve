"""The hook runner: ``sh -c`` in its own group, JSON on stdin, verdicts, the 64 KiB cap."""

from __future__ import annotations

import json
import os
import re
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from self_improve import config, gateway, hooks

from . import schemacheck

PAYLOAD = {"tool": "self-improve", "hook": "pre-draft", "object_type": "proposal"}


def spec(cmd: str, timeout: float = 20.0) -> dict[str, Any]:
    return {"cmd": cmd, "timeout": timeout, "async": False}


def run(*specs: dict[str, Any], payload: dict[str, Any] | None = None) -> hooks.HookResult:
    return hooks.run_pre(
        list(specs),
        name="pre-draft",
        object_id="sp-aaaaaaaa",
        object_type="proposal",
        payload=PAYLOAD if payload is None else payload,
    )


pytestmark = pytest.mark.usefixtures("fake_shell")


def test_no_hooks_continue() -> None:
    assert run().verdict == "continue"


def test_exit_zero_continues(tmp_path: Path) -> None:
    result = run(spec("exit 0"))
    assert (result.verdict, result.cause) == ("continue", "ok")


@pytest.mark.parametrize("code", [1, 2, 11, 12, 14, 126, 127, 255])
def test_any_other_nonzero_exit_vetoes(code: int) -> None:
    result = run(spec(f"exit {code}"))
    assert (result.verdict, result.cause) == ("veto", "exit")


def test_exit_13_escalates() -> None:
    result = run(spec("exit 13"))
    assert (result.verdict, result.cause) == ("escalate", "exit")


@pytest.mark.parametrize("name", ["KILL", "TERM", "SEGV"])
def test_death_by_a_signal_vetoes(name: str) -> None:
    result = run(spec(f"kill {name}"))
    assert (result.verdict, result.cause) == ("veto", "signal")


def test_a_timeout_vetoes_and_ends_the_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    result = run(spec(f"child {pid_file}; sleep 30", timeout=1.0))
    assert (result.verdict, result.cause) == ("veto", "timeout")
    assert time.monotonic() - started < 15
    child = int(pid_file.read_text())  # the exact pid the fake printed
    try:
        for _ in range(100):
            if not Path(f"/proc/{child}").exists() or "Z" in _state(child):
                break
            time.sleep(0.05)
        assert not Path(f"/proc/{child}").exists() or "Z" in _state(child)
    finally:
        try:
            os.kill(child, signal.SIGKILL)  # only the pid we recorded, never by pattern
        except ProcessLookupError:
            pass


def _state(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return "Z"


def test_a_shell_that_cannot_start_vetoes(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: list[str], **_kw: Any) -> gateway.CallResult:
        return gateway.CallResult(tuple(argv), None, "", "", error="FileNotFoundError: gone")

    monkeypatch.setattr(gateway, "run", refuse)
    result = run(spec("exit 0"))
    assert (result.verdict, result.cause) == ("veto", "not_started")


def test_a_result_without_a_return_code_vetoes_even_without_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def odd(argv: list[str], **_kw: Any) -> gateway.CallResult:
        return gateway.CallResult(tuple(argv), None, "", "")

    monkeypatch.setattr(gateway, "run", odd)
    result = run(spec("exit 0"))
    assert (result.verdict, result.cause) == ("veto", "not_started")


@pytest.mark.parametrize(
    ("code", "verdict", "cause"),
    [(0, "continue", "ok"), (1, "veto", "exit"), (13, "escalate", "exit")],
)
def test_a_hook_that_exits_leaving_a_child_on_its_pipes_returns_promptly(
    tmp_path: Path, code: int, verdict: str, cause: str
) -> None:
    """Once the hook itself has exited the call drains the pipes for a moment and returns, with
    the hook's own verdict; it does not wait out the hook timeout for the background child."""
    pid_file = tmp_path / "bg.pid"
    started = time.monotonic()
    try:
        result = run(spec(f"child {pid_file}; exit {code}", timeout=30.0))
        elapsed = time.monotonic() - started
        assert (result.verdict, result.cause) == (verdict, cause)
        assert elapsed < 10.0  # far under the 30 s hook timeout (drain is ~1 s)
    finally:
        try:
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
        except (ProcessLookupError, ValueError, FileNotFoundError):
            pass


def test_over_64_kib_is_cut_with_a_warning_and_the_exit_code_still_decides() -> None:
    result = run(spec(f"blast {hooks.STDOUT_CAP * 3}; exit 0"))
    assert result.verdict == "continue"
    assert result.warnings == ("hook_output_cut",)
    vetoed = run(spec(f"blast {hooks.STDOUT_CAP * 3}; exit 1"))
    assert vetoed.verdict == "veto" and vetoed.warnings == ("hook_output_cut",)


def test_exactly_64_kib_is_not_cut() -> None:
    result = run(spec(f"blast {hooks.STDOUT_CAP}; exit 0"))
    assert result.verdict == "continue" and result.warnings == ()


def test_a_hook_that_never_stops_printing_is_ended_by_its_timeout() -> None:
    result = run(spec("blast 1000000000000", timeout=1.0))
    assert (result.verdict, result.cause) == ("veto", "timeout")


def test_the_payload_is_json_on_stdin_and_the_command_is_not_substituted(tmp_path: Path) -> None:
    out, argv = tmp_path / "in.json", tmp_path / "argv.json"
    cmd = f"stdin {out}; argv {argv}"
    payload = {**PAYLOAD, "labels": ["a=b"], "text": "é  {id} $(touch x)"}
    assert run(spec(cmd), payload=payload).verdict == "continue"
    assert json.loads(out.read_text()) == payload
    assert out.read_text().isascii()  # ensure_ascii: no raw non-ASCII on the wire
    assert json.loads(argv.read_text())[1:] == ["-c", cmd]  # verbatim, nothing substituted


def test_the_environment_names_the_hook_and_drops_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_API_TOKEN", "t0ken-value")
    monkeypatch.setenv("DB_PASSWORD", "pw-value")
    monkeypatch.setenv("SSH_AUTH", "a-value")
    monkeypatch.setenv("KEEP_ME", "kept")
    monkeypatch.setenv("SELF_IMPROVE_HOOK", "forged")
    monkeypatch.setenv("SELF_IMPROVE_ID", "forged")
    env_file = tmp_path / "env.json"
    assert run(spec(f"env {env_file}")).verdict == "continue"
    env = json.loads(env_file.read_text())
    assert env["SELF_IMPROVE_HOOK"] == "pre-draft"
    assert env["SELF_IMPROVE_ID"] == "sp-aaaaaaaa"
    assert env["SELF_IMPROVE_OBJECT_TYPE"] == "proposal"
    assert env["KEEP_ME"] == "kept"
    assert not {"MY_API_TOKEN", "DB_PASSWORD", "SSH_AUTH"} & set(env)
    assert "t0ken-value" not in json.dumps(env)


def test_hooks_run_in_order_and_append(tmp_path: Path) -> None:
    log = tmp_path / "ran"
    result = run(spec(f"count {log}"), spec(f"count {log}"), spec(f"count {log}"))
    assert result.verdict == "continue"
    assert log.read_text().count("x") == 3


def test_the_first_veto_stops_the_rest(tmp_path: Path) -> None:
    log = tmp_path / "ran"
    result = run(spec(f"count {log}"), spec("exit 1"), spec(f"count {log}"))
    assert result.verdict == "veto" and log.read_text().count("x") == 1


def test_the_first_escalation_stops_the_rest(tmp_path: Path) -> None:
    log = tmp_path / "ran"
    result = run(spec("exit 13"), spec(f"count {log}"))
    assert result.verdict == "escalate" and not log.exists()


def test_a_drop_in_hook_list_and_a_user_hook_both_run(
    isolated_environment: Path, tmp_path: Path
) -> None:
    base = isolated_environment / ".config" / "self-improve"
    (base / "config.d").mkdir(parents=True)
    base.chmod(0o700)
    (base / "config.d").chmod(0o700)
    (base / "config.yaml").write_text(f'hooks:\n  pre-draft:\n    - cmd: "count {tmp_path}/ran"\n')
    (base / "config.yaml").chmod(0o600)
    (base / "config.d" / "10-extra.yaml").write_text(
        f'hooks:\n  pre-draft:\n    - cmd: "count {tmp_path}/ran"\n      timeout: 5\n'
    )
    (base / "config.d" / "10-extra.yaml").chmod(0o600)
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    cfg = config.load(strict=True)
    specs = hooks.configured(cfg, "pre-draft")
    assert [s["timeout"] for s in specs] == [30.0, 5.0]
    result = hooks.run_pre(
        specs, name="pre-draft", object_id="sp-aaaaaaaa", object_type="proposal", payload=PAYLOAD
    )
    assert result.verdict == "continue"
    assert (tmp_path / "ran").read_text().count("x") == 2


def test_a_name_without_hooks_is_empty() -> None:
    cfg_like = config.Config({"hooks": {}})
    assert hooks.configured(cfg_like, "pre-draft") == []


# --- decision_id ------------------------------------------------------------------------------


def test_a_decision_id_string_is_recorded() -> None:
    result = run(spec('out \'{"decision_id": "d-1"}\'; exit 0'))
    assert result.decision_ids == ("d-1",)


def test_a_decision_id_list_is_recorded_in_order() -> None:
    result = run(spec('out \'{"decision_id": ["d-1", "d.2"]}\'; exit 1'))
    assert result.verdict == "veto" and result.decision_ids == ("d-1", "d.2")


def test_decision_ids_of_every_hook_that_ran_are_collected() -> None:
    result = run(
        spec('out \'{"decision_id": "a"}\''), spec('out \'{"decision_id": "b"}\'; exit 13')
    )
    assert result.verdict == "escalate" and result.decision_ids == ("a", "b")


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '"decision_id"',
        "{}",
        '{"decision_id": 7}',
        '{"decision_id": null}',
        '{"decision_id": ""}',
        '{"decision_id": "has space"}',
        '{"decision_id": "tab\\tchar"}',
        '{"decision_id": "' + "a" * 129 + '"}',
        '{"decision_id": "\\u202e"}',
        '{"decision_id": {"x": 1}}',
        '{"decision_id": "a", "decision_id": "b"}',
    ],
)
def test_a_bad_decision_id_is_ignored_and_never_changes_the_verdict(text: str) -> None:
    result = run(spec(f"out '{text}'; exit 0"))
    assert result.verdict == "continue" and result.decision_ids == ()


def test_only_valid_entries_of_a_list_are_kept_and_the_list_is_capped() -> None:
    many = json.dumps({"decision_id": ["ok", "bad id", *[f"d{i}" for i in range(500)]]})
    result = run(spec(f"out '{many}'; exit 0"))
    assert result.decision_ids[0] == "ok" and "bad id" not in result.decision_ids
    assert len(result.decision_ids) == hooks.MAX_DECISION_IDS


def test_deeply_nested_output_is_ignored() -> None:
    deep = "[" * 5000 + "]" * 5000
    assert run(spec(f"out '{deep}'; exit 0")).decision_ids == ()


def test_the_output_of_a_timed_out_hook_is_not_read() -> None:
    result = run(spec('out \'{"decision_id": "late"}\'; sleep 30', timeout=0.6))
    assert result.verdict == "veto" and result.decision_ids == ()


def test_nothing_a_hook_prints_is_in_the_result() -> None:
    result = run(spec("out 'SECRET-OUT'; err 'SECRET-ERR'; exit 1"))
    assert "SECRET" not in repr(result)


# --- the payload ------------------------------------------------------------------------------


def test_the_event_id_matches_the_schema_grammar_and_differs_per_call() -> None:
    ids = {hooks.new_event_id() for _ in range(20)}
    assert len(ids) == 20
    assert all(re.fullmatch(r"ev-[a-z2-7]{26}", i) for i in ids)


def test_the_pre_draft_payload_validates_against_its_schema() -> None:
    payload = hooks.pre_draft_payload(
        proposal_id="sp-aaaaaaaa",
        labels=["retro=ra-abcdefgh", "candidate=c1"],
        retro_id="ra-abcdefgh",
        candidate_id="c1",
        revision=1,
        target_class="skill",
        risk="medium",
        tier="ordinary",
        model=None,
    )
    assert schemacheck.errors(payload, "hooks/pre-draft.json") == []
    assert payload["reads_third_party"] is False and payload["tainted"] is False
    assert payload["model"] is None
