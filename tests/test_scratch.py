"""The one private temporary state directory of the dry-run plan check and the probe."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from self_improve import scratch

SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"


def test_the_directory_is_private_has_a_tmp_dir_and_is_removed() -> None:
    with scratch.private_state("self-improve-x-") as state:
        root = state.root
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        assert stat.S_IMODE((root / "tmp").stat().st_mode) == 0o700
        assert root.name.startswith("self-improve-x-")
    assert not root.exists()


def test_it_is_removed_when_the_body_raises() -> None:
    seen: list[Path] = []
    with pytest.raises(RuntimeError):
        with scratch.private_state() as state:
            seen.append(state.root)
            raise RuntimeError("boom")
    assert not seen[0].exists()


def test_a_failing_scratch_mkdir_removes_the_root(monkeypatch: pytest.MonkeyPatch) -> None:
    roots: list[str] = []
    real = os.mkdir

    def mkdir(path: str, mode: int = 0o777, **kw: object) -> None:
        if not str(path).endswith("/tmp"):
            return real(path, mode, **kw)  # type: ignore[arg-type]  # mkdtemp's own call
        roots.append(os.path.dirname(path))
        raise OSError("no space")

    monkeypatch.setattr(os, "mkdir", mkdir)
    with pytest.raises(OSError):
        with scratch.private_state():
            pytest.fail("the body must not run")
    monkeypatch.setattr(os, "mkdir", real)
    assert len(roots) == 1 and not Path(roots[0]).exists()


def test_a_leftover_file_in_the_scratch_dir_does_not_break_the_exit() -> None:
    with scratch.private_state() as state:
        (state.root / "tmp" / "left").write_text("x")
    # the directory stays (it is not empty); nothing raised and nothing outside was touched


def test_only_this_module_makes_private_temporary_directories() -> None:
    users = [
        p.name
        for p in sorted(SRC.rglob("*.py"))
        if "mkdtemp(" in p.read_text() and p.name != "scratch.py"
    ]
    assert users == []
