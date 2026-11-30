"""The suite cannot reach the real home, even after ``monkeypatch.undo()``."""

from __future__ import annotations

from pathlib import Path

import pytest

from self_improve import gateway, store

from . import homeguard
from .conftest import REAL_HOME


def test_undoing_the_isolation_fixture_does_not_expose_the_real_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = homeguard.snapshot(REAL_HOME)
    monkeypatch.undo()  # also reverts the autouse isolation: home_dir is the real function again
    with pytest.raises(gateway.GatewayError, match="real home"):
        gateway.home_dir()
    with pytest.raises(gateway.GatewayError):
        gateway.state_dir()
    with pytest.raises(Exception):  # noqa: B017 - any refusal is fine, a write is not
        store.open_store()
    assert homeguard.diff(before, homeguard.snapshot(REAL_HOME)) == []


def test_snapshot_diff_sees_added_removed_and_changed_files(tmp_path: Path) -> None:
    state = tmp_path / ".local/state/self-improve"
    state.mkdir(parents=True)
    (state / "a").write_text("1")
    (state / "b").write_text("1")
    before = homeguard.snapshot(str(tmp_path))
    (state / "a").write_text("22")
    (state / "b").unlink()
    (state / "c").write_text("1")
    got = homeguard.diff(before, homeguard.snapshot(str(tmp_path)))
    assert f"added {state / 'c'}" in got and f"removed {state / 'b'}" in got
    assert f"changed {state / 'a'}" in got


def test_a_missing_watched_directory_is_an_empty_snapshot(tmp_path: Path) -> None:
    assert homeguard.snapshot(str(tmp_path)) == {}
