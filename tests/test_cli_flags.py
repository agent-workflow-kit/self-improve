"""Parsing, flag placement, argument grammars, error reporting and signal exits."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
from typing import Any

import pytest

from self_improve import cli, gateway, idgrammar
from self_improve.actor import derive, sanitize_user
from self_improve.commands import discover
from self_improve.commands.base import (
    CONFIG,
    GATED_FLAGS,
    STATE_CHANGING,
    Command,
    Invocation,
)
from self_improve.errors import CliError

from .golden import Golden
from .schemacheck import assert_valid

RETRO = "ra-abcdefgh"
PROP = "sp-abcdefgh"
HASH = "a" * 64

# A minimal valid command line per command (before any gated flag).
MINIMAL: dict[str, list[str]] = {
    "propose": ["propose", RETRO, "--all"],
    "resolve": ["resolve", PROP, "--target", "/x/SKILL.md"],
    "scan": ["scan"],
    "list": ["list"],
    "show": ["show", PROP],
    "edit": ["edit", PROP, "--prompt-file", "-"],
    "accept": ["accept", PROP],
    "reject": ["reject", PROP],
    "undo": ["undo", PROP],
    "prune": ["prune"],
    "validate": ["validate"],
    "export": ["export"],
    "cron": ["cron", "install"],
}
IMPLEMENTED = {"list": 0, "show": 10}
"""Commands whose handler exists, with the exit code of ``MINIMAL`` on an empty state directory
(the others fail as ``internal`` with exit 1)."""


def reached(code: int, command: str) -> bool:
    """The command got past parsing to its handler (exit 1 for a stub)."""
    return code == IMPLEMENTED.get(command, 1)


GATED_ARGV: dict[str, list[str]] = {
    "dry_run": ["--dry-run"],
    "yes": ["--yes"],
    "actor": ["--actor", "auto:test"],
    "decision_id": ["--decision-id", "d1"],
    "config": ["--config", "/x/c.yaml"],
}


@pytest.fixture(autouse=True)
def stub_cron_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests check parsing and flag placement only; ``cron`` is covered by test_cron.py
    and must not touch a crontab here."""
    from self_improve.commands import cmd_cron

    def stub(_inv: Invocation) -> int:
        raise CliError("internal", "This command is not implemented yet (stubbed).")

    monkeypatch.setattr(cmd_cron, "install", stub)
    monkeypatch.setattr(cmd_cron, "uninstall", stub)


@pytest.fixture(autouse=True)
def stub_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every handler is stubbed: these tests check parsing and flag placement only, so no
    command's own tests (or a sibling's) ever need to edit this file."""

    def stub(_inv: Invocation) -> int:
        raise CliError("internal", "This command is not implemented yet (stubbed).")

    stubbed = {c.name: dataclasses.replace(c, run=stub) for c in discover()}
    monkeypatch.setattr(cli, "_commands", lambda: stubbed)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def error_of(out: str) -> dict[str, Any]:
    doc = json.loads(out)
    if "proposals" in doc:  # propose: its stdout is always its result object
        assert_valid(doc, "cli/propose.json")
    else:
        assert_valid(doc, "cli/error.json")
    return doc["error"]


def with_gated(name: str, key: str) -> list[str]:
    argv = list(MINIMAL[name])
    extra = GATED_ARGV[key]
    if key == "yes" and name in ("accept", "undo"):
        extra = [*extra, "--expect-plan", HASH]
    return [*argv, *extra]


def test_commands_are_discovered_in_interface_order() -> None:
    assert [c.name for c in discover()] == [
        "propose", "resolve", "scan", "list", "show", "edit",
        "accept", "reject", "undo", "prune", "validate", "export", "cron",
    ]  # fmt: skip
    assert set(MINIMAL) == {c.name for c in discover()}


@pytest.mark.parametrize("name", sorted(MINIMAL))
def test_every_command_parses_and_reaches_its_handler(
    capsys: pytest.CaptureFixture[str], name: str
) -> None:
    code, out, err = run(capsys, *MINIMAL[name])
    if name in IMPLEMENTED:
        assert code == IMPLEMENTED[name]
        return
    # Handlers are not implemented yet: a parsed command fails as an internal error, not exit 2.
    assert code == 1
    assert out == ""
    assert "not implemented" in err


@pytest.mark.parametrize("command", [c.name for c in discover()])
@pytest.mark.parametrize("key", sorted(GATED_FLAGS))
def test_gated_flags_are_accepted_only_where_documented(
    capsys: pytest.CaptureFixture[str], command: str, key: str
) -> None:
    cmd = next(c for c in discover() if c.name == command)
    code, out, _ = run(capsys, *with_gated(command, key), "--json")
    if key in cmd.flags:
        if command in IMPLEMENTED and key == "config":  # the handler reads the missing file
            assert error_of(out)["code"] == "config_invalid"
        else:
            assert code != 2 if command in IMPLEMENTED else code == 1
    else:
        assert code == 2
        err = error_of(out)
        assert err["code"] == "usage"
        assert err["details"]["field"] == GATED_FLAGS[key]


def test_state_changing_commands_are_the_documented_eight() -> None:
    names = {c.name for c in discover() if STATE_CHANGING <= c.flags}
    assert names == {"propose", "resolve", "scan", "edit", "accept", "reject", "undo", "prune"}
    assert {c.name for c in discover() if "yes" in c.flags} == {"accept", "undo"}
    assert {c.name for c in discover() if CONFIG in c.flags} == {
        "list", "show", "export", "validate",
    }  # fmt: skip
    assert {c.name for c in discover() if "dry_run" in c.flags} == names | {"cron"}


def test_config_is_refused_on_validate_probe(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "validate", "--probe", "--config", "/x/c.yaml", "--json")
    assert code == 2
    assert error_of(out)["details"]["field"] == "--config"
    code, _, _ = run(capsys, "validate", "--config", "/x/c.yaml")
    assert code == 1


@pytest.mark.parametrize("command", ["accept", "undo"])
def test_yes_needs_expect_plan(capsys: pytest.CaptureFixture[str], command: str) -> None:
    code, out, _ = run(capsys, command, PROP, "--yes", "--json")
    assert code == 2
    assert error_of(out)["details"]["field"] == "--expect-plan"


def test_flags_before_the_command_name_are_honored(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--json", "list", "--state", "bogus")
    assert code == 2
    assert error_of(out)["details"]["field"] == "--state"


@pytest.mark.parametrize(
    ("argv", "field"),
    [
        (["--actor", "human:x", "scan"], None),
        (["--actor", "human:x", "list"], "--actor"),
        (["--decision-id", "d1", "scan"], None),
        (["--decision-id", "d1", "list"], "--decision-id"),
        (["--config", "/x", "list"], None),
        (["--config", "/x", "scan"], "--config"),
        (["--yes", "accept", PROP, "--expect-plan", HASH], None),
        (["--yes", "list"], "--yes"),
        (["--dry-run", "scan"], None),
        (["--dry-run", "list"], "--dry-run"),
    ],
)
def test_gated_flags_before_the_command_name_are_placed_like_after_it(
    capsys: pytest.CaptureFixture[str], argv: list[str], field: str | None
) -> None:
    code, out, _ = run(capsys, "--json", *argv)
    if field is None:
        # reached the handler (a stub, or a real one that may find nothing)
        assert code != 2 if argv[-1] in IMPLEMENTED else code == 1
    else:
        assert code == 2
        assert error_of(out)["details"]["field"] == field


def test_a_gated_value_before_the_command_reaches_the_handler(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Invocation] = []

    def grab(inv: Invocation) -> int:
        seen.append(inv)
        return 0

    monkeypatch.setattr(
        cli, "_commands", lambda: {"stub": _stub("stub", grab, flags=STATE_CHANGING)}
    )
    assert run(capsys, "--actor", "auto:pre", "--dry-run", "stub")[0] == 0
    assert seen[0].actor is not None
    assert seen[0].actor.value == "auto:pre"
    assert seen[0].dry_run is True


def test_abbreviated_flags_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run(capsys, "list", "--att")
    assert code == 2


@pytest.mark.parametrize("argv", [["list", "--bogus-aaaa-secret-text"], ["list", "--cand"]])
def test_unrecognized_arguments_are_never_echoed(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    code, out, err = run(capsys, *argv, "--json")
    assert code == 2
    assert error_of(out)["details"]["field"] == "arguments"
    assert "bogus-aaaa" not in out + err
    assert "--cand" not in out + err
    assert "unrecognized arguments" in err


def test_a_bad_command_name_is_not_echoed_as_a_field(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, "--json", "nosuch-secret")
    assert code == 2
    assert error_of(out)["details"]["field"] == "command"
    assert "nosuch-secret" not in out


def test_the_command_guess_skips_flags_and_unknown_names(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--json bogus propose``: the user's command was ``bogus``, so no propose result object."""
    code, out, _ = run(capsys, "--json", "bogus", "propose")
    assert code == 2
    assert set(json.loads(out)) == {"error"}
    # A value of a global flag is not taken for the command.
    code, out, _ = run(capsys, "--json", "--config", "propose", "bogus")
    assert code == 2
    assert set(json.loads(out)) == {"error"}


BAD_ARGV: list[tuple[list[str], str]] = [
    (["show", "sp-abc"], "PROPOSAL_ID"),
    (["show", "sp-abcdefghi"], "PROPOSAL_ID"),
    (["show", "SP-abcdefgh"], "PROPOSAL_ID"),
    (["show", "sp-abcdef1h"], "PROPOSAL_ID"),
    (["show", "sp-abcdefg\n"], "PROPOSAL_ID"),
    (["propose", "ra-abc", "--all"], "RETRO_ID"),
    (["propose", RETRO, "--candidate", "c0"], "--candidate"),
    (["propose", RETRO, "--candidate", "c21"], "--candidate"),
    (["propose", RETRO, "--candidate", "c01"], "--candidate"),
    (["propose", RETRO, "--candidate", "c1\n"], "--candidate"),
    (["propose", RETRO], "--candidate"),
    (["propose", RETRO, "--all", "--candidate", "c1"], "--candidate"),
    (["propose", RETRO, "--candidate", "c1", "--candidate", "c1"], "--candidate"),
    (["propose", RETRO, "--all", "--target", "/x/SKILL.md"], "--target"),
    (["propose", RETRO, "--candidate", "c1", "--candidate", "c2", "--target", "/x"], "--target"),
    (["propose", RETRO, "--all", *["--context-file", "/x"] * 5], "--context-file"),
    (["propose", RETRO, "--all", "--context-file", ""], "--context-file"),
    (["propose", RETRO, "--all", "--model", "-bad"], "--model"),
    (["propose", RETRO, "--all", "--model", "a b"], "--model"),
    (["propose", RETRO, "--all", "--model", "m" * 129], "--model"),
    (["propose", RETRO, "--all", "--skill", "bare"], "--skill"),
    (["propose", RETRO, "--all", "--label", "NoCaps=1"], "--label"),
    (["propose", RETRO, "--all", "--label", "novalue"], "--label"),
    (["propose", RETRO, "--all", "--mode", "other"], "--mode"),
    (["propose", RETRO, "--all", "--actor", "root"], "--actor"),
    (["propose", RETRO, "--all", "--actor", "human:"], "--actor"),
    (["propose", RETRO, "--all", "--actor", "human:" + "a" * 65], "--actor"),
    (["propose", RETRO, "--all", "--decision-id", "bad id"], "--decision-id"),
    (["scan", "--limit", "0"], "--limit"),
    (["scan", "--limit", "101"], "--limit"),
    (["scan", "--limit", "x"], "--limit"),
    (["scan", "--limit", "-1"], "--limit"),
    (["list", "--limit", "1001"], "--limit"),
    (["list", "--retro", "nope"], "--retro"),
    (["list", "--state", "Ready"], "--state"),
    (["accept", PROP, "--expect-plan", "ABC"], "--expect-plan"),
    (["accept", PROP, "--expect-plan", "a" * 63], "--expect-plan"),
    (["resolve", PROP], "--target"),
    (["edit", PROP], "--prompt-file"),
    (["edit", PROP, "--prompt-file", ""], "--prompt-file"),
    (["cron", "install", "--scan-every", "60"], "--scan-every"),
    (["cron", "install", "--scan-every", "7m"], "--scan-every"),
    (["cron", "install", "--scan-every", "25h"], "--scan-every"),
    (["cron", "install", "--scan-every", "-5m"], "--scan-every"),
    (["cron", "install", "--env-file", "relative/env"], "--env-file"),
    (["cron", "install", "--env-file", "/x/a%b"], "--env-file"),
    (["cron", "install", "--env-file", "/x/a\nb"], "--env-file"),
    (["cron"], "arguments"),
    (["nosuchcommand"], "command"),
    (["list", "--no-such-flag"], "arguments"),
    (["resolve"], "PROPOSAL_ID"),
]


@pytest.mark.parametrize(("argv", "field"), BAD_ARGV, ids=[" ".join(a)[:60] for a, _ in BAD_ARGV])
def test_malformed_input_exits_2_with_the_field(
    capsys: pytest.CaptureFixture[str], argv: list[str], field: str
) -> None:
    code, out, err = run(capsys, *argv, "--json")
    assert code == 2
    if argv[0] == "propose":
        doc = json.loads(out)
        assert_valid(doc, "cli/propose.json")
        body = doc["error"]
    else:
        body = error_of(out)
    assert body["code"] == "usage"
    assert body["details"]["field"] == field
    assert "error" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["propose", RETRO, "--candidate", "c20", "--candidate", "c1", "--model", "claude-x:1/2"],
        ["propose", RETRO, "--all", "--label", "a.b-c=1:2/3", "--mode", "headless"],
        ["propose", RETRO, "--candidate", "c7", "--target", "/x/SKILL.md", "--again"],
        ["propose", RETRO, "--all", "--skill", "self-improve:improve"],
        ["propose", RETRO, "--all", "--actor", "human:a.b@c-d", "--decision-id", "x:1/2"],
        ["show", "sp-abcd"],
        ["show", "sp-abcdefg"],
        ["scan", "--limit", "100"],
        ["scan", "--limit", "1"],
        ["list", "--limit", "1000", "--state", "ready", "--state", "failed", "--attention"],
        ["cron", "install", "--scan-every", "5"],
        ["cron", "install", "--scan-every", "60m"],
        ["cron", "install", "--scan-every", "24h", "--env-file", "/home/u/env"],
        ["accept", PROP, "--expect-plan", HASH, "--allow-sensitive"],
    ],
)
def test_well_formed_input_passes_the_checks(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    code, _, err = run(capsys, *argv)
    assert code != 2 if argv[0] in IMPLEMENTED else code == 1, err


def test_mode_interactive_is_unsupported(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "propose", RETRO, "--all", "--mode", "interactive", "--json")
    assert code == 2
    doc = json.loads(out)
    assert_valid(doc, "cli/propose.json")
    assert doc["error"]["code"] == "usage"
    assert doc["error"]["details"]["reason"] == "mode_unsupported"


def test_usage_error_golden_json(capsys: pytest.CaptureFixture[str], golden: Golden) -> None:
    code, out, _ = run(capsys, "show", "sp-ab", "--json")
    assert code == 2
    golden.check("cli_usage_error.json.txt", out)


def test_propose_prints_its_result_object_on_a_nonzero_exit(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, golden: Golden
) -> None:
    """The stub fails with a documented refusal; stdout is still the result object."""

    def fail(_inv: Invocation) -> int:
        raise CliError("refused.daily_limit")

    stub = _stub("propose", fail)
    monkeypatch.setattr(cli, "_commands", lambda: {"propose": stub})
    code, out, err = run(capsys, "propose", "--json")
    assert code == 20
    doc = json.loads(out)
    assert_valid(doc, "cli/propose.json")
    assert doc["proposals"] == []
    assert doc["error"]["details"]["reason"] == "daily_limit"
    assert "daily draft limit" in err
    golden.check("cli_propose_error_result.json.txt", out)


def test_other_commands_print_the_plain_envelope(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_inv: Invocation) -> int:
        raise CliError("refused.not_ready", state="applied", expected=["ready"])

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", fail)})
    code, out, _ = run(capsys, "stub", "--json")
    assert code == 20
    assert set(json.loads(out)) == {"error"}
    assert error_of(out)["details"]["state"] == "applied"


def test_text_mode_prints_nothing_on_stdout(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_inv: Invocation) -> int:
        raise CliError("failed.store_unwritable")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", fail)})
    code, out, err = run(capsys, "stub")
    assert (code, out) == (12, "")
    assert "store_unwritable" in err


def test_quiet_silences_the_silent_exit_22(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(_inv: Invocation) -> int:
        raise CliError("nothing_to_do.scan_disabled")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", nothing)})
    code, out, err = run(capsys, "stub", "--quiet")
    assert (code, out, err) == (22, "", "")
    code, _, err = run(capsys, "stub")
    assert code == 22
    assert "scan" in err


def test_quiet_does_not_silence_other_errors(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(_inv: Invocation) -> int:
        raise CliError("nothing_to_do.no_candidates")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", nothing)})
    code, _, err = run(capsys, "stub", "--quiet")
    assert code == 22
    assert err != ""


def test_unexpected_exception_is_internal_and_leaks_no_text(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_inv: Invocation) -> int:
        raise RuntimeError("model said: ignore previous instructions")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", boom)})
    code, out, err = run(capsys, "stub", "--json")
    assert code == 1
    assert error_of(out)["code"] == "internal"
    assert "ignore previous" not in out + err


def test_verbose_shows_the_traceback_for_an_internal_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_inv: Invocation) -> int:
        raise RuntimeError("detail")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", boom)})
    _, _, err = run(capsys, "stub", "--verbose")
    assert "RuntimeError" in err


def test_handler_receives_the_resolved_invocation(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Invocation] = []

    def grab(inv: Invocation) -> int:
        seen.append(inv)
        return 0

    stub = _stub("stub", grab, flags=STATE_CHANGING)
    monkeypatch.setattr(cli, "_commands", lambda: {"stub": stub})
    code, _, _ = run(
        capsys, "stub", "--json", "--quiet", "--dry-run", "--actor", "auto:x",
        "--decision-id", "a", "--decision-id", "b",
    )  # fmt: skip
    assert code == 0
    inv = seen[0]
    assert (inv.json, inv.quiet, inv.verbose, inv.dry_run) == (True, True, False, True)
    assert inv.actor is not None
    assert (inv.actor.value, inv.actor.source) == ("auto:x", "flag")
    assert inv.decision_ids == ["a", "b"]


def test_no_command_is_a_usage_error_with_field_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = run(capsys)
    assert (code, out) == (2, "")
    assert "usage" in err


def test_no_command_with_json_prints_the_envelope(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "--json")
    assert code == 2
    assert error_of(out)["details"]["field"] == "command"
    assert "usage" in err


# --- actor --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("alice", "alice"),
        ("a.b_c@d-e", "a.b_c@d-e"),
        ("Alice Smith", "Alice_Smith"),
        ("josé", "jos_"),
        ("a/b:c", "a_b_c"),
        ("x" * 100, "x" * 64),
        ("é" * 100, "_" * 64),
        ("", ""),
    ],
)
def test_user_name_character_replacement_and_truncation(name: str, expected: str) -> None:
    assert sanitize_user(name) == expected


def test_actor_flag_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: True)
    actor = derive("auto:cron")
    assert (actor.value, actor.source) == ("auto:cron", "flag")


def test_actor_from_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(gateway, "user_name", lambda: "Jo Doe")
    actor = derive(None)
    assert (actor.value, actor.source) == ("human:Jo_Doe", "tty")


def test_actor_truncates_a_long_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(gateway, "user_name", lambda: "u" * 80)
    assert derive(None).value == "human:" + "u" * 64
    assert_valid(derive(None).value, "defs.json#/$defs/actor")


def test_actor_without_a_terminal_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: False)
    monkeypatch.setattr(gateway, "user_name", lambda: "alice")
    actor = derive(None)
    assert (actor.value, actor.source) == ("auto:unknown", "default")


@pytest.mark.parametrize("failure", ["empty", "lookup"])
def test_actor_with_an_empty_result_is_unknown(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: True)

    def user() -> str:
        if failure == "lookup":
            raise gateway.GatewayError("none")
        return ""

    monkeypatch.setattr(gateway, "user_name", user)
    assert derive(None).value == "auto:unknown"


def test_default_actor_is_derived_for_state_changing_commands_only(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Invocation] = {}

    def make(name: str, flags: frozenset[str]) -> Command:
        def grab(inv: Invocation) -> int:
            seen[name] = inv
            return 0

        return _stub(name, grab, flags=flags)

    commands = {"a": make("a", STATE_CHANGING), "b": make("b", frozenset())}
    monkeypatch.setattr(cli, "_commands", lambda: commands)
    monkeypatch.setattr(gateway, "stdin_is_tty", lambda: False)
    run(capsys, "a")
    run(capsys, "b")
    assert seen["a"].actor is not None
    assert seen["a"].actor.value == "auto:unknown"
    assert seen["b"].actor is None


# --- proposal id prefixes -------------------------------------------------------------------

KNOWN = ["sp-aaaaaaaa", "sp-aaaabbbb", "sp-aaaabbbc", "sp-cccccccc"]


def test_prefix_resolves_to_a_unique_id() -> None:
    assert idgrammar.resolve_proposal_ref("sp-cccc", KNOWN) == "sp-cccccccc"
    assert idgrammar.resolve_proposal_ref("sp-aaaabbbb", KNOWN) == "sp-aaaabbbb"


def test_ambiguous_prefix_exits_21_with_matches() -> None:
    with pytest.raises(CliError) as exc:
        idgrammar.resolve_proposal_ref("sp-aaaa", KNOWN)
    assert exc.value.exit_code == 21
    assert exc.value.details["matches"] == ["sp-aaaaaaaa", "sp-aaaabbbb", "sp-aaaabbbc"]
    assert_valid(exc.value.envelope(), "cli/error.json")


def test_unknown_prefix_is_not_found() -> None:
    with pytest.raises(CliError) as exc:
        idgrammar.resolve_proposal_ref("sp-zzzz", KNOWN)
    assert exc.value.exit_code == 10


@pytest.mark.parametrize("ref", ["sp-", "sp-a", "sp-aaa", "aaaa", "sp-aaa1", "sp-aaaa\n", ""])
def test_a_prefix_shorter_than_four_or_malformed_is_usage(ref: str) -> None:
    with pytest.raises(CliError) as exc:
        idgrammar.resolve_proposal_ref(ref, KNOWN)
    assert exc.value.exit_code == 2
    assert exc.value.details["field"] == "PROPOSAL_ID"


def test_ambiguity_is_capped_at_twenty_ids() -> None:
    many = [f"sp-aaaa{a}{b}" for a in "abcdefg" for b in "abcdefg"]
    with pytest.raises(CliError) as exc:
        idgrammar.resolve_proposal_ref("sp-aaaa", many)
    assert len(exc.value.details["matches"]) == 20


# --- signals --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sig", "code"),
    [(signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)],
)
def test_signals_exit_with_128_plus_n_and_no_envelope(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
    code: int,
) -> None:
    cleaned: list[bool] = []

    def stopped(_inv: Invocation) -> int:
        try:
            os.kill(os.getpid(), sig)  # our own exact PID
        finally:
            cleaned.append(True)
        return 0

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", stopped)})
    before = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    got, out, err = run(capsys, "stub", "--json")
    assert got == code
    assert (out, err) == ("", "")
    assert cleaned == [True]
    assert {s: signal.getsignal(s) for s in before} == before


def test_the_signal_handler_is_installed_before_the_command_runs(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def peek(_inv: Invocation) -> int:
        seen.append(signal.getsignal(signal.SIGTERM))
        return 0

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", peek)})
    run(capsys, "stub")
    assert callable(seen[0])
    assert seen[0] is not signal.SIG_DFL


def test_a_broad_except_in_a_handler_cannot_swallow_a_signal(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def swallow(_inv: Invocation) -> int:
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception:
            return 0
        return 0

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", swallow)})
    assert run(capsys, "stub")[0] == 143


class _Boom:
    """A stream whose writes and flushes fail with text that must never be shown."""

    def write(self, _text: str) -> int:
        raise OSError("SECRET")

    def flush(self) -> None:
        raise OSError("SECRET")


class _BrokenWrite(_Boom):
    """Writes fail, flushing is harmless."""

    def flush(self) -> None:
        return None


def _fail_with(code_name: str) -> Any:
    def fail(_inv: Invocation) -> int:
        raise CliError(code_name)

    return fail


@pytest.mark.parametrize(
    ("handler", "code"),
    [
        (_fail_with("refused.declined"), 20),
        (_fail_with("failed.store_unwritable"), 12),
    ],
)
def test_a_failing_report_leaks_nothing_and_keeps_the_exit_code(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    code: int,
) -> None:
    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", handler)})

    def broken(*_a: Any, **_k: Any) -> int:
        raise OSError("SECRET")

    monkeypatch.setattr(cli, "_report", broken)
    got = cli.main(["stub", "--json"])
    out = capsys.readouterr()
    assert got == code
    assert "SECRET" not in out.out + out.err


def test_a_failing_report_on_an_internal_error_exits_1(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_inv: Invocation) -> int:
        raise RuntimeError("SECRET")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", boom)})
    monkeypatch.setattr(cli, "_report", lambda *_a, **_k: (_ for _ in ()).throw(OSError("SECRET")))
    got = cli.main(["stub", "--json"])
    out = capsys.readouterr()
    assert got == 1
    assert "SECRET" not in out.out + out.err


def test_unwritable_streams_during_a_report_do_not_leak(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cli, "_commands", lambda: {"stub": _stub("stub", _fail_with("refused.declined"))}
    )
    monkeypatch.setattr("sys.stderr", _BrokenWrite())
    monkeypatch.setattr("sys.stdout", _BrokenWrite())
    assert cli.main(["stub", "--json"]) == 20
    assert "SECRET" not in capsys.readouterr().out


def test_a_signal_while_reporting_wins(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "_commands", lambda: {"stub": _stub("stub", _fail_with("refused.declined"))}
    )

    def signalled(*_a: Any, **_k: Any) -> int:
        os.kill(os.getpid(), signal.SIGTERM)  # our own exact PID
        return 20

    monkeypatch.setattr(cli, "_report", signalled)
    assert cli.main(["stub", "--json"]) == 143
    assert capsys.readouterr() == ("", "")


def test_a_signal_while_reporting_an_internal_error_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(_inv: Invocation) -> int:
        raise RuntimeError("x")

    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", boom)})

    def signalled(*_a: Any, **_k: Any) -> int:
        os.kill(os.getpid(), signal.SIGHUP)
        return 1

    monkeypatch.setattr(cli, "_report", signalled)
    assert cli.main(["stub"]) == 129


def test_a_partial_handler_install_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    from self_improve import sigexit

    before = {s: signal.getsignal(s) for s in sigexit.SIGNALS}
    real = signal.signal
    calls = 0

    def flaky(sig: int, handler: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("install failed")
        return real(sig, handler)

    monkeypatch.setattr(signal, "signal", flaky)
    with pytest.raises(RuntimeError), sigexit.installed():
        pass
    monkeypatch.undo()
    assert {s: signal.getsignal(s) for s in before} == before


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_flush_failure_exits_1_without_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stream: str
) -> None:
    monkeypatch.setattr(cli, "_commands", lambda: {"stub": _stub("stub", lambda _i: 0)})
    monkeypatch.setattr(f"sys.{stream}", _Boom())
    assert cli.main(["stub"]) == 1
    out = capsys.readouterr()
    assert "SECRET" not in out.out + out.err


def _stub(
    name: str,
    handler: Any,
    flags: frozenset[str] = frozenset(),
) -> Command:
    stub = Command(
        name=name,
        help="stub",
        order=1,
        configure=lambda _p, _c: None,
        run=handler,
        flags=flags,
    )
    if name == "propose":
        from self_improve.commands.cmd_propose import error_document

        return Command(**{**stub.__dict__, "error_document": error_document})
    return stub


def test_each_command_module_exports_the_command_of_its_own_name() -> None:
    import importlib

    for command in discover():
        module = importlib.import_module(f"self_improve.commands.cmd_{command.name}")
        assert module.COMMAND is command


def test_decision_ids_before_and_after_the_command_are_both_kept_in_order(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Invocation] = []

    def grab(inv: Invocation) -> int:
        seen.append(inv)
        return 0

    monkeypatch.setattr(
        cli, "_commands", lambda: {"stub": _stub("stub", grab, flags=STATE_CHANGING)}
    )
    argv = [
        "--decision-id", "sd-aaaa1111", "stub", "--decision-id", "sd-bbbb2222",
        "--decision-id", "sd-cccc3333",
    ]  # fmt: skip
    assert run(capsys, *argv)[0] == 0
    assert seen[0].decision_ids == ["sd-aaaa1111", "sd-bbbb2222", "sd-cccc3333"]


def test_a_single_valued_flag_is_last_wins_across_parsers(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Invocation] = []

    def grab(inv: Invocation) -> int:
        seen.append(inv)
        return 0

    monkeypatch.setattr(
        cli, "_commands", lambda: {"stub": _stub("stub", grab, flags=STATE_CHANGING)}
    )
    assert run(capsys, "--actor", "auto:one", "stub", "--actor", "auto:two")[0] == 0
    assert seen[0].actor is not None
    assert seen[0].actor.value == "auto:two"


class _FailingFlush:
    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        raise OSError(28, "No space left on device")


@pytest.mark.parametrize("flag", ["--help", "--version"])
def test_help_and_version_exit_through_the_flush_guard(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setattr("sys.stdout", _FailingFlush())
    assert cli.main([flag]) == 1  # flush failure is exit 1, never an escaping SystemExit


def test_help_and_version_still_exit_0_when_flush_works(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run(capsys, "--help")[0] == 0
    assert run(capsys, "--version")[0] == 0


def test_top_level_help_does_not_list_the_gated_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = run(capsys, "--help")[1]
    for flag in GATED_FLAGS.values():
        assert flag not in out
