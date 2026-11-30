"""A fake controlling terminal for the confirmation: nothing here touches the real terminal."""

from __future__ import annotations

import io
import sys
from types import TracebackType

import pytest

from self_improve import gateway


class FakeTty:
    """Records what is written and answers ``readline`` from a script."""

    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.written: list[str] = []
        self.reads = 0
        self.closed = False
        self.events: list[str] = []

    def write(self, text: str) -> int:
        self.written.append(text)
        self.events.append("write")
        return len(text)

    def flush(self) -> None:
        self.events.append("flush")

    def discard_input(self) -> None:
        self.events.append("discard")

    def readline(self, limit: int = -1) -> str:
        self.reads += 1
        self.events.append("read")
        line = self.answers.pop(0) if self.answers else ""
        return line if limit < 0 else line[:limit]

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeTty:
        return self

    def __exit__(
        self,
        _t: type[BaseException] | None,
        _v: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def text(self) -> str:
        return "".join(self.written)


class Tripwire(io.StringIO):
    """Standard input that fails the test when anything reads it."""

    def read(self, *_a: object) -> str:
        raise AssertionError("standard input was read")

    def readline(self, *_a: object) -> str:
        raise AssertionError("standard input was read")


def install(monkeypatch: pytest.MonkeyPatch, *answers: str) -> FakeTty:
    """Patch ``gateway.open_foreground_tty`` to return a fake that answers ``answers``; standard
    input becomes a tripwire (and says it is a terminal, to tempt a lazy implementation)."""
    tty = FakeTty(list(answers))
    monkeypatch.setattr(gateway, "open_foreground_tty", lambda: tty)
    monkeypatch.setattr(sys, "stdin", Tripwire())
    return tty


def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> object:
        raise gateway.NoTerminalError("no terminal")

    monkeypatch.setattr(gateway, "open_foreground_tty", fail)
    monkeypatch.setattr(sys, "stdin", Tripwire())


def background(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> object:
        raise gateway.NotForegroundError("background")

    monkeypatch.setattr(gateway, "open_foreground_tty", fail)
    monkeypatch.setattr(sys, "stdin", Tripwire())
