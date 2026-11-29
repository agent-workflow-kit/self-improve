"""The golden and schema helpers that every later --json test uses."""

from __future__ import annotations

from pathlib import Path

import pytest

from .golden import Golden
from .schemacheck import SCHEMAS, assert_valid, errors, schema_files


def test_golden_matches_and_detects_a_difference(tmp_path: Path) -> None:
    g = Golden(root=tmp_path)
    (tmp_path / "a.txt").write_text("hello\n")
    g.check("a.txt", "hello\n")
    with pytest.raises(AssertionError):
        g.check("a.txt", "hello!\n")


def test_golden_missing_file_fails_with_a_hint(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="update-golden"):
        Golden(root=tmp_path).check("nope.txt", "x")


def test_golden_update_writes_the_file(tmp_path: Path) -> None:
    Golden(root=tmp_path, update=True).check("sub/b.txt", "new\n")
    assert (tmp_path / "sub/b.txt").read_text() == "new\n"
    Golden(root=tmp_path).check("sub/b.txt", "new\n")


@pytest.mark.parametrize("name", ["../x", "/etc/x", "a/../../x"])
def test_golden_refuses_names_outside_the_root(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        Golden(root=tmp_path, update=True).check(name, "x")


def test_golden_json_is_ascii_sorted_and_newline_terminated(tmp_path: Path) -> None:
    g = Golden(root=tmp_path, update=True)
    g.check_json("j.json", {"b": "é", "a": 1})
    assert (tmp_path / "j.json").read_text() == '{\n  "a": 1,\n  "b": "\\u00e9"\n}\n'


def test_schema_helper_accepts_and_rejects() -> None:
    assert_valid({"retros": [], "truncated": False}, "pinned/retro-list.json")
    assert errors({"retros": "x"}, "pinned/retro-list.json")
    with pytest.raises(AssertionError):
        assert_valid({}, "pinned/retro-list.json")


def test_schema_helper_follows_cross_file_refs() -> None:
    row = {"id": "not-an-id"}
    assert errors({"retros": [row], "truncated": False}, "pinned/retro-list.json")


def test_every_schema_is_valid_against_its_metaschema() -> None:
    import json

    from jsonschema import Draft202012Validator

    files = schema_files()
    assert files
    for path in files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc.get("$schema") == "https://json-schema.org/draft/2020-12/schema", path
        Draft202012Validator.check_schema(doc)
    assert SCHEMAS.is_dir()


def test_every_pinned_schema_is_recorded_in_pinned_md() -> None:
    from .schemacheck import SCHEMAS

    pinned = SCHEMAS / "pinned"
    notes = (pinned / "PINNED.md").read_text(encoding="utf-8")
    missing = [p.name for p in sorted(pinned.rglob("*.json")) if f"`{p.name}`" not in notes]
    assert missing == []
