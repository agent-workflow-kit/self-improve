"""Load-independent timing helpers: process CPU time, best of a few runs, ratio to a baseline."""

from __future__ import annotations

import time
from collections.abc import Callable

# Only catches a true blowup (an exponential or badly quadratic regression); never the gate for
# ordinary slowness, which the ratio checks cover.
LOOSE_CEILING_SECONDS = 30.0


def cpu_seconds(fn: Callable[[], object], runs: int = 1) -> float:
    """Best (minimum) process CPU time of ``runs`` calls, so a busy machine does not count."""
    best = float("inf")
    for _ in range(runs):
        start = time.process_time()
        fn()
        best = min(best, time.process_time() - start)
    return best


def assert_cpu_under(fn: Callable[[], object], ceiling: float = LOOSE_CEILING_SECONDS) -> None:
    used = cpu_seconds(fn)
    assert used < ceiling, f"{used:.2f}s CPU (ceiling {ceiling}s)"


def assert_cpu_within_ratio(
    fn: Callable[[], object], baseline: Callable[[], object], factor: float, floor: float = 0.05
) -> None:
    """``fn`` costs at most ``factor`` times ``baseline`` (plus ``floor``), best of 3 each."""
    base = cpu_seconds(baseline, runs=3)
    used = cpu_seconds(fn, runs=3)
    assert used <= factor * base + floor, f"{used:.3f}s vs baseline {base:.3f}s (x{factor})"
    assert used < LOOSE_CEILING_SECONDS
