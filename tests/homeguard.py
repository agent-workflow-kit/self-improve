"""Keep the suite away from the real home, whatever a test does to its fixtures.

Two layers that do not depend on the isolation fixture surviving (``monkeypatch.undo()`` reverts
it): ``conftest`` registers the real home with ``gateway.forbid_home`` at import time, so
``gateway.home_dir()`` raises instead of returning it; and a read-only snapshot of the real
state and config directories is compared after every test and at session end.
"""

from __future__ import annotations

import os
from pathlib import Path

WATCHED = (".local/state/self-improve", ".config/self-improve")
LIVE_WATCHED = (
    *WATCHED,
    ".local/state/claude-session",
    ".local/state/session-audit",
    ".config/claude-session",
    ".config/session-audit",
    ".claude/projects",
)
"""What the billed live test (tests/test_live_draft.py) compares around its run. Not the default
``WATCHED``: ``.claude/projects`` and the real claude-session and session-audit paths change
whenever other work runs on the machine, so they cannot be a per-test guard of the whole suite
(the live module reports changes there as notes; only the self-improve paths are fatal)."""

Snapshot = dict[str, tuple[int, int, bool]]


def snapshot(home: str, watched: tuple[str, ...] = WATCHED) -> Snapshot:
    """Existence, mtime and size of everything under the watched directories (``lstat`` only)."""
    seen: Snapshot = {}
    for rel in watched:
        top = Path(home) / rel
        stack = [top]
        while stack:
            path = stack.pop()
            try:
                st = path.lstat()
            except OSError:
                continue
            is_dir = os.path.isdir(path) and not path.is_symlink()
            seen[str(path)] = (st.st_mtime_ns, st.st_size, is_dir)
            if is_dir:
                try:
                    stack.extend(path.iterdir())
                except OSError:
                    continue
    return seen


def diff(before: Snapshot, after: Snapshot) -> list[str]:
    changed = [f"added {p}" for p in sorted(after.keys() - before.keys())]
    changed += [f"removed {p}" for p in sorted(before.keys() - after.keys())]
    common = sorted(before.keys() & after.keys())
    changed += [f"changed {p}" for p in common if before[p] != after[p]]
    return changed
