# ruff: noqa: F811, F401
"""The live apply race scenarios, run without the opt-in (issue #42; run with ``-m process``).

``tests/test_live_race.py`` is the human's run of the same scenarios (``tests/liverace.py``) under
``make live``. This module runs them in the process-marked set so the code was exercised before:
real files, a real writer process and the real exchange rename of the temporary home's filesystem.
It spends nothing and writes nothing outside the private temporary home.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from self_improve import store

from . import liverace
from .test_apply import (  # noqa: F401  (fixtures)
    clock,
    db,
    no_tty,
    target,
)

pytestmark = pytest.mark.process


def test_a_rename_style_writer_in_the_exchange_window_is_caught(
    db: store.Store, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = liverace.injected_rename(db, target, monkeypatch)
    assert facts["problems"] == [], facts
    if facts["exchange_supported"]:  # the window was really reached and the apply was stale
        assert facts["writer_answers"] == ["done"] and facts["exit"] == 20, facts


def test_free_running_rounds_never_lose_a_save_or_leave_a_file(
    db: store.Store, isolated_environment: Path
) -> None:
    seen: list[dict[str, object]] = []
    results = liverace.run_free_rounds(db, isolated_environment / "w" / "rounds", seen.append)
    assert [r["problems"] for r in results] == [[] for _ in results], results
    assert len(seen) == len(liverace.ROUND_DELAYS)


def test_an_open_descriptor_writer_loses_its_save_as_documented(
    db: store.Store, target: Path
) -> None:
    facts = liverace.open_descriptor(db, target)
    assert facts["problems"] == [], facts
    assert facts["writer_save_lost"] is True


def test_the_filesystem_type_is_read_from_the_mount_table(tmp_path: Path) -> None:
    assert liverace.fs_type(tmp_path) != ""
    assert liverace.fs_type(Path("/proc/self/nonexistent/x")) in {"proc", "unknown"}
