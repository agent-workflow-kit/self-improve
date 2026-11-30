"""The confirmation: terminal only, exact ``y``, everything else refuses."""

from __future__ import annotations

import ast

import pytest

from self_improve import confirm
from self_improve.errors import CliError

from . import faketty

H = "ab" * 32


def ask(sensitive: bool = False) -> None:
    confirm.ask("REVIEW\n", "SUMMARY", plan_sha256=H, sensitive=sensitive)


def test_y_confirms_and_the_terminal_gets_review_summary_and_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tty = faketty.install(monkeypatch, "y\n")
    ask()
    assert tty.text == "REVIEW\nSUMMARY\n" + confirm.PROMPT
    assert tty.closed


def test_sensitive_prompt_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    tty = faketty.install(monkeypatch, "y\n")
    ask(sensitive=True)
    assert tty.text.endswith(confirm.PROMPT_SENSITIVE)
    assert "SENSITIVE" in confirm.PROMPT_SENSITIVE


@pytest.mark.parametrize(
    "answer",
    ["", "\n", "n\n", "Y\n", "yes\n", " y\n", "y \n", "y", "y\r\n", "yy\n", "\ty\n", "y\x00\n",
     "у\n", "y\n" + "x" * 100, "n\ny\n", "--yes\n"],
)  # fmt: skip
def test_anything_but_the_exact_line_declines(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    faketty.install(monkeypatch, answer)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.details["reason"] == "declined"
    assert err.value.exit_code == 20
    assert err.value.details["plan_sha256"] == H


def test_no_terminal_is_needs_human_with_the_plan_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    faketty.no_terminal(monkeypatch)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.exit_code == 13
    assert err.value.details == {"reason": "needs_human", "plan_sha256": H}


def test_a_background_job_is_needs_human(monkeypatch: pytest.MonkeyPatch) -> None:
    faketty.background(monkeypatch)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.exit_code == 13


def test_a_failing_terminal_is_needs_human_never_a_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tty = faketty.install(monkeypatch, "y\n")

    def broken(_limit: int = -1) -> str:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(tty, "readline", broken)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.exit_code == 13
    assert tty.closed


def test_a_write_failure_never_reads_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    tty = faketty.install(monkeypatch, "y\n")

    def broken(_text: str) -> int:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(tty, "write", broken)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.exit_code == 13
    assert tty.reads == 0


def test_never_reads_stdin_or_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SELF_IMPROVE_YES", "YES", "CONFIRM"):
        monkeypatch.setenv(name, "y")
    faketty.install(monkeypatch, "n\n")  # standard input is a tripwire
    with pytest.raises(CliError):
        ask()


def test_non_ascii_text_is_a_programming_error(monkeypatch: pytest.MonkeyPatch) -> None:
    tty = faketty.install(monkeypatch, "y\n")
    with pytest.raises(ValueError):
        confirm.ask("café\n", "S", plan_sha256=H, sensitive=False)
    assert tty.written == []


def test_the_answer_read_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    tty = faketty.install(monkeypatch, "y" * 10_000)
    seen: list[int] = []
    original = tty.readline

    def spy(limit: int = -1) -> str:
        seen.append(limit)
        return original(limit)

    monkeypatch.setattr(tty, "readline", spy)
    with pytest.raises(CliError):
        ask()
    assert seen == [confirm.MAX_ANSWER]


def test_input_is_discarded_after_the_review_is_shown_and_right_before_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tty = faketty.install(monkeypatch, "y\n")
    ask()
    assert tty.events == ["write", "flush", "discard", "read"]


def test_a_failed_discard_is_needs_human_and_never_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    tty = faketty.install(monkeypatch, "y\n")

    def broken() -> None:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(tty, "discard_input", broken)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.exit_code == 13
    assert tty.reads == 0


def test_undecodable_answer_bytes_decline_with_the_plan_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tty = faketty.install(monkeypatch, "y\n")

    def bad(_limit: int = -1) -> str:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(tty, "readline", bad)
    with pytest.raises(CliError) as err:
        ask()
    assert err.value.exit_code == 20
    assert err.value.details["reason"] == "declined"
    assert err.value.details["plan_sha256"] == H


def test_the_module_only_uses_the_foreground_tty_and_the_gateway_error() -> None:
    with open(confirm.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    used = {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Name)
        and n.value.id == "gateway"
    }
    assert used == {"open_foreground_tty", "GatewayError"}


def test_the_module_never_names_standard_input() -> None:
    with open(confirm.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"sys", "stdin", "input", "environ", "os", "getenv"}
