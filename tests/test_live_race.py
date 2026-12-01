# ruff: noqa: F811, F401
"""``live``: the apply race against a real rename-style writer and an open-descriptor writer
(issue #42). Spends nothing; needs the live opt-in (``SELF_IMPROVE_LIVE_DRAFT=1``, no CI variable).

The scenarios are ``tests/liverace.py`` (also run by ``tests/test_live_race_rehearsal.py`` without
the opt-in). Everything happens in the private temporary home of each test, on the filesystem that
holds the pytest temporary directory: to test another filesystem, point ``--basetemp`` at it
(``docs/live-suite.md``). Each test prints a ``live_fact`` line with the filesystem type and the
outcome for the human to copy into #43.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, store

from . import livedraft as ld
from . import liverace
from .conftest import REAL_ENVIRON
from .test_apply import (  # noqa: F401  (fixtures)
    clock,
    db,
    no_tty,
    target,
)

pytestmark = pytest.mark.live


@pytest.fixture(autouse=True)
def live_opt_in() -> None:
    try:
        ld.evaluate_unbilled(REAL_ENVIRON)
    except ld.LiveSkipped as exc:
        pytest.skip(str(exc))
    except ld.LiveRefused as exc:
        pytest.fail(f"refused: {exc}", pytrace=False)


def emit(key: str, ok: bool, **facts: Any) -> None:
    print(ld.fact_line(key, "pass" if ok else "FAIL", **facts), file=sys.__stderr__, flush=True)


def test_a_rename_style_writer_is_caught_by_the_exchange_post_check(
    db: store.Store,
    target: Path,
    isolated_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = liverace.injected_rename(db, target, monkeypatch)
    emit("race_rename", facts["problems"] == [], part="injected", **facts)
    assert facts["problems"] == [], facts


def test_free_running_writer_rounds_keep_every_save(
    db: store.Store, isolated_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = liverace.run_free_rounds(
        db, isolated_environment / "w" / "rounds", lambda r: None, monkeypatch
    )
    problems = [p for r in results for p in r["problems"]]
    emit(
        "race_rename",
        not problems,
        part="free rounds",
        rounds=results,
        exchange_supported=gateway.exchange_supported(),
        fs=liverace.fs_type(isolated_environment),
    )
    assert problems == [], results


def test_an_open_descriptor_writer_loses_its_save_as_documented(
    db: store.Store, target: Path
) -> None:
    facts = liverace.open_descriptor(db, target)
    emit("race_fd", facts["problems"] == [], **facts)
    assert facts["problems"] == [], facts
    assert facts["writer_save_lost"] is True
