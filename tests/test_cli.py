import importlib.metadata

import pytest

from self_improve.cli import main


def test_version_prints_the_installed_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert (
        capsys.readouterr().out.strip()
        == f"self-improve {importlib.metadata.version('self-improve')}"
    )


def test_version_is_read_from_metadata_not_a_constant(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "9.8.7")
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.strip() == "self-improve 9.8.7"


def test_no_args_returns_usage_error() -> None:
    assert main([]) == 2
