"""The refusal step of ``make live`` (issue #42): ``python -m tests.livegate``.

Runs the same gate as the billed tests (``livedraft.evaluate``) before pytest starts, so a missing
opt-in, login, binary or a CI environment stops ``make live`` with a clear message and a non-zero
status, and the spend plan is printed first. It starts no program and prints no login value.
``make live`` never sets the opt-in for the person: the cost gate is a deliberate human step.
"""

from __future__ import annotations

import os
import shutil
import sys

from . import livedraft


def main() -> int:
    code, text = livedraft.gate_report(os.environ, shutil.which)
    print(text, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
