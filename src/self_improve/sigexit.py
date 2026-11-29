"""Signal exits: SIGHUP, SIGINT and SIGTERM end the command with 129, 130 and 143, no envelope.

The handler raises ``SignalExit`` (a ``BaseException``, like ``KeyboardInterrupt``, so a broad
``except Exception`` cannot swallow it) in the main thread, so ``finally`` blocks still run and a
command can record ``interrupted`` before the exit.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator
from types import FrameType
from typing import Any

SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


class SignalExit(BaseException):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def exit_code(signum: int) -> int:
    return 128 + signum


def _handler(signum: int, _frame: FrameType | None) -> None:
    raise SignalExit(exit_code(signum))


@contextlib.contextmanager
def installed() -> Iterator[None]:
    """Install the handlers (main thread only) and restore the previous ones on exit."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous: list[tuple[signal.Signals, Any]] = []
    try:
        for sig in SIGNALS:
            # Record the old handler before replacing it, so a partial install is restored.
            previous.append((sig, signal.getsignal(sig)))
            signal.signal(sig, _handler)
        yield
    finally:
        for sig, old in previous:
            signal.signal(sig, old)
