"""Bounded parsers for structured targets: hostile inputs, limits and the structured rules."""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from self_improve import parse
from self_improve.parse import ParseError

MAX = 262144
SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"


def load(kind: str, text: str, max_bytes: int = MAX) -> object:
    return parse.parse_text(kind, text, max_bytes=max_bytes)


# --- classification -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("settings.json", "json"),
        ("a.b.JSON", "json"),
        ("x.yaml", "yaml"),
        ("x.yml", "yaml"),
        ("x.toml", "toml"),
        ("x.json.md", None),
        ("x.md", None),
        ("json", None),
        (".json", None),
        ("x.jsonc", None),
        ("x.json ", None),
        ("", None),
    ],
)
def test_classify_uses_the_last_extension(name: str, kind: str | None) -> None:
    assert parse.classify(name) == kind


# --- JSON -----------------------------------------------------------------------------------


def test_json_parses_plain_documents() -> None:
    assert load("json", '{"a": [1, 2.5, null, true, "x"]}') == {"a": [1, 2.5, None, True, "x"]}


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "a": 2}',
        '{"o": {"k": 1, "k": 1}}',
        '[{"k": 1, "k": 2}]',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        "[1e999]",
        "[-1e999]",
        "",
        "   ",
        '{"a": 1',  # truncated
        '{"a": 1}{',  # trailing junk
        '{"a": 1} // c',  # JSONC comment
        '{"a": "\x00"}',  # NUL inside a string
        "\x00",
        '{"a": "\ud800"}'.encode("ascii", "backslashreplace").decode("ascii") + "}",
        "[" + "9" * 5000 + "]",  # int digit limit
    ],
)
def test_json_refuses_hostile_text(text: str) -> None:
    with pytest.raises(ParseError):
        load("json", text)


def test_json_duplicate_key_error_names_the_key() -> None:
    with pytest.raises(ParseError, match="duplicate"):
        load("json", '{"hooks": 1, "hooks": 2}')


def test_json_lone_surrogate_escape_is_accepted_or_refused_but_never_crashes() -> None:
    # json.loads accepts the escape \ud800; a str holding it cannot be encoded, so the walk and
    # size check must not raise anything but ParseError.
    try:
        load("json", '{"a": "\\ud800"}')
    except ParseError:
        pass


def test_json_depth_prescan_boundary() -> None:
    ok = "[" * 64 + "]" * 64
    assert load("json", ok) is not None
    with pytest.raises(ParseError, match="depth"):
        load("json", "[" * 65 + "]" * 65)


def test_json_prescan_stops_before_the_parser_recurses() -> None:
    # Far deeper than the interpreter would recurse; the pre-scan refuses it first, and an
    # unterminated opener run is refused for depth, not by a RecursionError deep in the parser.
    with pytest.raises(ParseError, match="depth"):
        load("json", "[" * 200_000)
    with pytest.raises(ParseError, match="depth"):
        load("json", '{"a":' * 40_000)


def test_json_prescan_ignores_brackets_inside_strings() -> None:
    text = '{"a": "' + "[" * 500 + '", "b": "\\"' + "[" * 500 + '"}'
    assert load("json", text) == {"a": "[" * 500, "b": '"' + "[" * 500}


def test_json_prescan_handles_escaped_backslash_before_quote() -> None:
    # "\\" ends the string; the following brackets are structure and count.
    text = '["\\\\"' + ",[" * 70 + "]" * 70 + "]"
    with pytest.raises(ParseError, match="depth"):
        load("json", text)


def test_json_wide_but_flat_is_fine_until_the_node_limit() -> None:
    assert len(load("json", "[" + ",".join(["0"] * 50_000) + "]")) == 50_000  # type: ignore[arg-type]
    with pytest.raises(ParseError, match="nodes"):
        load("json", "[" + ",".join(["0"] * 100_001) + "]", max_bytes=10**6)


# --- size and text checks -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["json", "yaml", "toml"])
def test_size_cap_counts_utf8_bytes(kind: str) -> None:
    text = {"json": '"é"', "yaml": "é", "toml": 'a = "é"'}[kind]
    n = len(text.encode())
    assert len(text) < n
    load(kind, text, max_bytes=n)
    with pytest.raises(ParseError, match="bytes"):
        load(kind, text, max_bytes=n - 1)


@pytest.mark.parametrize("kind", ["json", "yaml", "toml"])
def test_nul_and_unencodable_text_are_refused(kind: str) -> None:
    with pytest.raises(ParseError):
        load(kind, "a\x00b")
    with pytest.raises(ParseError):
        load(kind, "a\ud800b")


def test_unknown_kind_and_bad_cap_are_programmer_errors() -> None:
    with pytest.raises(ValueError, match="kind"):
        load("xml", "<a/>")
    with pytest.raises(ValueError, match="max_bytes"):
        load("json", "{}", max_bytes=-1)


# --- YAML -----------------------------------------------------------------------------------


def test_yaml_parses_plain_documents() -> None:
    assert load("yaml", "a: [1, 2]\nb: {c: d}\n") == {"a": [1, 2], "b": {"c": "d"}}


def test_yaml_empty_document_is_none() -> None:
    assert load("yaml", "") is None


@pytest.mark.parametrize(
    "text",
    [
        "a: !!python/object/apply:os.system ['echo hi']\n",
        "a: !!python/name:os.system\n",
        "!!python/object:builtins.object {}\n",
        "a: 1\n---\nb: 2\n",  # multi-document
        "a: [1, 2\n",  # truncated
        "a: *missing\n",
        "\tbad: tab\n",
        "a: \x07\n",  # control character
        "? [a, b]\n: 1\n",  # unhashable key
    ],
)
def test_yaml_refuses_unsafe_and_malformed_text(text: str) -> None:
    with pytest.raises(ParseError):
        load("yaml", text)


def test_yaml_python_tag_never_executes(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    with pytest.raises(ParseError):
        load("yaml", f"!!python/object/apply:pathlib.Path.touch [!!python/object:pathlib.Path {marker}]\n")
    assert not marker.exists()


def test_yaml_deep_flow_nesting_is_refused_not_crashed() -> None:
    with pytest.raises(ParseError):
        load("yaml", "[" * 100_000 + "]" * 100_000)
    with pytest.raises(ParseError):
        load("yaml", "a: " + "[" * 100_000)
    with pytest.raises(ParseError):
        load("yaml", "".join(f"{' ' * i}- \n" for i in range(0, 120)) + " " * 120 + "- x\n")


def test_yaml_depth_boundary() -> None:
    assert load("yaml", "[" * 64 + "]" * 64) is not None
    with pytest.raises(ParseError, match="depth"):
        load("yaml", "[" * 65 + "]" * 65)


def _billion_laughs(levels: int, fan: int) -> str:
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    for i in range(1, levels):
        refs = ", ".join([f"*a{i - 1}"] * fan)
        lines.append(f"a{i}: &a{i} [{refs}]")
    return "\n".join(lines) + "\n"


def test_yaml_alias_expansion_over_the_node_limit_is_refused() -> None:
    with pytest.raises(ParseError, match="nodes"):
        load("yaml", _billion_laughs(10, 9))


def test_yaml_alias_expansion_under_the_limit_is_accepted() -> None:
    assert load("yaml", _billion_laughs(3, 3)) is not None


def test_yaml_pathological_aliases_stop_at_the_node_limit_quickly() -> None:
    text = _billion_laughs(25, 9)
    assert len(text) < MAX
    started = time.monotonic()
    with pytest.raises(ParseError, match="nodes"):
        load("yaml", text)
    assert time.monotonic() - started < 5.0


def test_yaml_self_referential_anchor_is_refused() -> None:
    with pytest.raises(ParseError):
        load("yaml", "a: &a [*a]\n")
    with pytest.raises(ParseError):
        load("yaml", "&a {k: *a}\n")


def test_yaml_many_aliases_to_one_scalar_count_each_reach() -> None:
    text = "base: &b value\nlist: [" + ", ".join(["*b"] * 100_001) + "]\n"
    with pytest.raises(ParseError, match="nodes"):
        load("yaml", text, max_bytes=10**6)


def test_yaml_scalars_with_special_values_stay_scalars() -> None:
    tree = load("yaml", "a: .nan\nb: 2001-01-01\nc: !!set {x, y}\nd: !!binary aGk=\n")
    assert isinstance(tree, dict)


# --- TOML -----------------------------------------------------------------------------------


def test_toml_parses_plain_documents() -> None:
    assert load("toml", '[a]\nb = [1, 2]\nc = "x"\n') == {"a": {"b": [1, 2], "c": "x"}}


@pytest.mark.parametrize(
    "text",
    [
        "a = ",
        "a = 1\na = 2\n",
        "[a\n",
        "a = nan\nb = 1\n" + "a = 1",
        'a = "\x00"',
        "a = " + "[" * 100_000,
        "a = " + "[" * 5000 + "]" * 5000,
    ],
)
def test_toml_refuses_hostile_text(text: str) -> None:
    with pytest.raises(ParseError):
        load("toml", text)


def test_toml_depth_over_the_limit_is_refused() -> None:
    deep = "a = " + "[" * 65 + "]" * 65
    with pytest.raises(ParseError, match="depth"):
        load("toml", deep)


def test_toml_node_limit() -> None:
    text = "a = [" + ",".join(["0"] * 100_001) + "]\n"
    with pytest.raises(ParseError, match="nodes"):
        load("toml", text, max_bytes=10**6)


# --- RecursionError, MemoryError and arbitrary parser failures are "does not parse" ----------


@pytest.mark.parametrize("exc", [RecursionError("deep"), MemoryError(), RuntimeError("odd")])
def test_parser_failures_count_as_unparsable(
    exc: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> object:
        raise exc

    monkeypatch.setattr(parse.tomllib, "loads", boom)
    with pytest.raises(ParseError, match="does not parse"):
        load("toml", "a = 1")
    monkeypatch.setattr(parse.json, "loads", boom)
    with pytest.raises(ParseError, match="does not parse"):
        load("json", "{}")
    monkeypatch.setattr(parse, "_yaml_load", boom)
    with pytest.raises(ParseError, match="does not parse"):
        load("yaml", "a: 1")


def test_walk_recursion_error_is_unparsable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parse, "_walk_check", lambda _t: (_ for _ in ()).throw(RecursionError()))
    with pytest.raises(ParseError):
        load("json", "{}")


# --- the structured rule: parse, top-level type, trust keys -----------------------------------


def check(name: str, pre: str, post: str) -> parse.StructuredCheck:
    return parse.check_structured(name, pre, post, max_bytes=MAX)


def test_non_structured_target_is_not_checked() -> None:
    result = check("notes.md", "{", "}")
    assert result == parse.StructuredCheck(checked=False)
    assert result.ok


def test_unparsable_pre_image_skips_the_rule() -> None:
    result = check("settings.json", '{"a": 1, // comment\n}', "garbage")
    assert not result.checked
    assert result.ok
    assert not result.trust_key_changed


def test_pre_image_that_trips_a_limit_also_skips_the_rule() -> None:
    result = check("a.json", '{"a": 1, "a": 2}', "garbage")
    assert not result.checked


@pytest.mark.parametrize(
    ("name", "pre", "post"),
    [
        ("a.json", '{"a": 1}', '{"a": 1,}'),
        ("a.json", '{"a": 1}', '{"a": 1, "a": 2}'),
        ("a.json", '{"a": 1}', '{"a": NaN}'),
        ("a.yaml", "a: 1\n", "a: [1\n"),
        ("a.yml", "a: 1\n", "a: !!python/name:os.system\n"),
        ("a.toml", "a = 1\n", "a = \n"),
    ],
)
def test_edit_that_breaks_a_parsing_file_fails_the_parse_rule(
    name: str, pre: str, post: str
) -> None:
    result = check(name, pre, post)
    assert result.checked
    assert not result.ok
    assert result.rule == "parse"
    assert result.detail


@pytest.mark.parametrize(
    ("name", "pre", "post"),
    [
        ("a.json", '{"a": 1}', "[1]"),
        ("a.json", "[1]", '{"a": 1}'),
        ("a.json", '{"a": 1}', '"text"'),
        ("a.yaml", "a: 1\n", "- a\n"),
        ("a.yaml", "a: 1\n", ""),  # mapping to null
        ("a.yaml", "a: 1\n", "text\n"),
        ("a.yaml", "- 1\n", "x: 1\n"),
    ],
)
def test_changed_top_level_type_fails_the_parse_rule(name: str, pre: str, post: str) -> None:
    result = check(name, pre, post)
    assert result.checked
    assert result.rule == "parse"
    assert not result.ok
    assert "top-level" in result.detail


def test_same_top_level_type_passes() -> None:
    assert check("a.json", '{"a": 1}', '{"b": 2}').ok
    assert check("a.json", "[1]", "[2, 3]").ok
    assert check("a.toml", "a = 1\n", "b = 2\n").ok
    assert check("a.yaml", "a: 1\n", "a: 2\n").ok


def test_top_level_types_are_compared_as_python_types() -> None:
    # int vs float vs bool are different Python types even though 1 == 1.0 == True.
    assert not check("a.json", "1", "1.0").ok
    assert not check("a.json", "1", "true").ok
    assert check("a.json", "1", "2").ok


@pytest.mark.parametrize("key", sorted(parse.TRUST_KEYS))
def test_changed_value_under_a_trust_key_sets_the_warning(key: str) -> None:
    result = check("a.json", f'{{"{key}": {{"x": 1}}, "z": 0}}', f'{{"{key}": {{"x": 2}}, "z": 0}}')
    assert result.ok
    assert result.trust_key_changed


def test_trust_key_set_is_the_documented_one() -> None:
    assert parse.TRUST_KEYS == frozenset(
        "hooks env permissions sandbox mcpServers enabledPlugins extraKnownMarketplaces "
        "apiKeyHelper statusLine allow deny".split()
    )


def test_unchanged_trust_keys_and_other_changes_do_not_warn() -> None:
    pre = '{"hooks": {"a": [1, {"b": 2}]}, "name": "x"}'
    post = '{"name": "y", "hooks": {"a": [1, {"b": 2}]}}'  # key order does not matter
    assert not check("a.json", pre, post).trust_key_changed


def test_added_or_removed_trust_key_sets_the_warning() -> None:
    assert check("a.json", '{"a": 1}', '{"a": 1, "env": {}}').trust_key_changed
    assert check("a.json", '{"deny": [], "a": 1}', '{"a": 1}').trust_key_changed


def test_trust_key_comparison_is_type_strict() -> None:
    assert check("a.json", '{"env": 1}', '{"env": 1.0}').trust_key_changed
    assert check("a.json", '{"env": 1}', '{"env": true}').trust_key_changed
    assert check("a.json", '{"env": [0]}', '{"env": [false]}').trust_key_changed
    assert check("a.json", '{"env": {"a": 1}}', '{"env": [["a", 1]]}').trust_key_changed


def test_trust_keys_are_matched_exactly_and_only_at_top_level() -> None:
    assert not check("a.json", '{"x": {"hooks": 1}}', '{"x": {"hooks": 2}}').trust_key_changed
    assert not check("a.json", '{"Hooks": 1}', '{"Hooks": 2}').trust_key_changed
    assert not check("a.json", '{"hooks ": 1}', '{"hooks ": 2}').trust_key_changed


def test_trust_warning_for_yaml_and_toml() -> None:
    assert check("a.yaml", "env:\n  A: 1\n", "env:\n  A: 2\n").trust_key_changed
    assert check("a.toml", "[env]\nA = 1\n", "[env]\nA = 2\n").trust_key_changed
    assert not check("a.toml", "[env]\nA = 1\n", "[env]\nA = 1\n[x]\nb = 1\n").trust_key_changed


def test_trust_warning_is_not_set_for_list_roots_or_failed_parses() -> None:
    assert not check("a.json", '["hooks"]', '["env"]').trust_key_changed
    assert not check("a.json", '{"env": 1}', '{"env": 2').trust_key_changed


def test_trust_comparison_shared_dag_does_not_explode() -> None:
    base = _billion_laughs(5, 9)  # about 75k reaches per tree, under the node limit
    pre = "env:\n" + "".join(f"  {line}\n" for line in base.splitlines())
    started = time.monotonic()
    result = check("a.yaml", pre, pre)
    assert time.monotonic() - started < 5.0
    assert not result.trust_key_changed


# --- the frontmatter zone reader ---------------------------------------------------------------


def zone(text: str) -> tuple[list[int], list[int]]:
    z = parse.frontmatter_zone(text)
    return list(z.zone), sorted(z.frozen)


def test_plain_frontmatter_zone() -> None:
    assert zone("---\ndescription: x\n---\nbody\n") == ([1], [0])  # the opener is frozen


def test_zone_frozen_lines_include_the_opener_and_everything_before_it() -> None:
    z = parse.frontmatter_zone("<!-- c -->\n\n---\ndescription: x\n---\nbody\n")
    assert list(z.zone) == [3]
    assert sorted(z.frozen) == [0, 1, 2]  # lines up to the opener; the first line is line 0


def test_zone_first_nonblank_line_is_frozen() -> None:
    z = parse.frontmatter_zone("\n \t\nTitle\n---\na: b\n---\n")
    assert 2 in z.frozen
    assert list(z.zone) == [4]


def test_no_opener_and_not_suspect_means_empty_zone() -> None:
    z = parse.frontmatter_zone("# Title\ntext\n")
    assert list(z.zone) == []
    assert sorted(z.frozen) == [0]


def test_suspect_first_without_any_fence_means_all_lines() -> None:
    z = parse.frontmatter_zone("- item\nx\ny\n")
    assert list(z.zone) == [0, 1, 2]
    for first in ("-x", ".x", "+x", "  \t-x", "﻿-x"):
        assert list(parse.frontmatter_zone(f"{first}\nb\n").zone) == [0, 1]


def test_opener_must_be_within_the_first_20_lines() -> None:
    inside = "\n".join(["x"] * 19 + ["---", "a: b", "---"])
    assert list(parse.frontmatter_zone(inside).zone) == [20]
    outside = "\n".join(["x"] * 20 + ["---", "a: b", "---"])
    z = parse.frontmatter_zone(outside)
    assert list(z.zone) == []  # no opener, first line 'x' is not suspect


def test_suspect_first_with_a_late_fence_is_not_all_lines() -> None:
    text = "- item\n" + "y\n" * 25 + "---\n"
    assert list(parse.frontmatter_zone(text).zone) == []


def test_unclosed_opener_makes_the_rest_the_zone() -> None:
    z = parse.frontmatter_zone("---\na: b\nc: d\n")
    assert list(z.zone) == [1, 2]


def test_zone_ends_at_the_next_fence_like_line() -> None:
    for closer in ("---", "...", "+++", "-----", "  ---  ", "﻿---"):
        z = parse.frontmatter_zone(f"---\na: b\n{closer}\nbody\n---\n")
        assert list(z.zone) == [1], closer


@pytest.mark.parametrize(
    "line", ["---", "----", "...", "+++", "++++", " --- ", "\t---\t", "---\r", "﻿---"]
)
def test_fence_regex_matches_fence_like_lines(line: str) -> None:
    assert parse.FENCE.fullmatch(line + "\n")
    assert parse.FENCE.fullmatch(line)


@pytest.mark.parametrize(
    "line", ["--", "..", "++", "-- -", "--- x", "x---", "...x", "-.-", "", "---\u0085"]
)
def test_fence_regex_rejects_other_lines(line: str) -> None:
    assert not parse.FENCE.fullmatch(line + "\n")


def test_zone_reader_splits_on_lf_only() -> None:
    # U+2028, U+0085 and form feeds are not line breaks for this rule.
    z = parse.frontmatter_zone("---\na: b ---\nc: d\n---\n")
    assert list(z.zone) == [1, 2]
    z = parse.frontmatter_zone("---\r\na: b\r\n---\r\n")
    assert list(z.zone) == [1]


def test_zone_reader_on_hostile_sizes_is_linear() -> None:
    text = "---\n" + "a: b\n" * 50_000 + "---\n"
    started = time.monotonic()
    z = parse.frontmatter_zone(text)
    assert len(z.zone) == 50_000
    assert time.monotonic() - started < 5.0
    assert list(parse.frontmatter_zone("").zone) == []
    assert list(parse.frontmatter_zone("\n\n\n").zone) == []


@pytest.mark.parametrize(
    "line",
    [
        "description: A short thing\n",
        "argument-hint: (a|b)\r\n",
        "description: x",
        "description: " + "x" * 299,
    ],
)
def test_fm_line_accepts_the_closed_forms(line: str) -> None:
    assert parse.FM_LINE.fullmatch(line)


@pytest.mark.parametrize(
    "line",
    [
        " description: x\n",
        "name: x\n",
        "description:x\n",
        "description: -x\n",
        "description: a --- b\n",
        "description: a +++ b\n",
        "description: a ... b\n",
        "description: " + "x" * 301,
        "description: a\rb\n",
        "hooks: x\n",
        "description: \n",
    ],
)
def test_fm_line_rejects_everything_else(line: str) -> None:
    assert not parse.FM_LINE.fullmatch(line)


def test_zone_mapping_check() -> None:
    ok = parse.zone_is_valid
    assert ok(["description: a\n", "argument-hint: b\n"])
    assert ok([])
    assert not ok(["description: a\n", "description: b\n"])  # duplicate key
    assert not ok(["- a\n"])  # not a mapping
    assert not ok(["a: [\n"])  # does not parse
    assert not ok(["a: !!python/name:os.system\n"])


# --- lint: no unsafe YAML loader anywhere ------------------------------------------------------

BANNED_YAML_ATTRS = {
    "load",
    "load_all",
    "unsafe_load",
    "unsafe_load_all",
    "full_load",
    "full_load_all",
    "Loader",
    "FullLoader",
    "UnsafeLoader",
    "BaseLoader",
    "CLoader",
    "CFullLoader",
    "CUnsafeLoader",
    "CBaseLoader",
    "add_constructor",
    "add_multi_constructor",
}
SAFE_LOADERS = {"SafeLoader", "CSafeLoader"}


def yaml_violations(source: str, where: str = "<src>") -> list[str]:
    """Names reaching ``yaml`` that are not ``safe_load`` or ``load`` with a safe loader."""
    tree = ast.parse(source)
    yaml_names = {"yaml"}
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] == "yaml" and a.asname:
                    yaml_names.add(a.asname)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "yaml":
            found += [
                f"{where}:{node.lineno} imports yaml.{a.name}"
                for a in node.names
                if a.name in BANNED_YAML_ATTRS or a.name == "*"
            ]
    allowed_load_attrs: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "load"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in yaml_names
        ):
            loader = next((k.value for k in node.keywords if k.arg == "Loader"), None)
            if loader is None and len(node.args) == 2:
                loader = node.args[1]
            if (
                isinstance(loader, ast.Attribute)
                and isinstance(loader.value, ast.Name)
                and loader.value.id in yaml_names
                and loader.attr in SAFE_LOADERS
            ):
                allowed_load_attrs.add(id(node.func))
                allowed_load_attrs.add(id(loader))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in yaml_names
            and node.attr in BANNED_YAML_ATTRS
            and id(node) not in allowed_load_attrs
        ):
            found.append(f"{where}:{node.lineno} uses yaml.{node.attr}")
        if isinstance(node, ast.Name) and node.id in {"FullLoader", "UnsafeLoader", "CLoader"}:
            found.append(f"{where}:{node.lineno} uses {node.id}")
    return found


def test_no_source_file_uses_an_unsafe_yaml_loader() -> None:
    problems: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        problems += yaml_violations(path.read_text(encoding="utf-8"), str(path.name))
    assert problems == []


@pytest.mark.parametrize(
    "source",
    [
        "import yaml\nyaml.load(t)\n",
        "import yaml\nyaml.load(t, Loader=yaml.Loader)\n",
        "import yaml\nyaml.load(t, Loader=yaml.FullLoader)\n",
        "import yaml\nyaml.load(t, yaml.UnsafeLoader)\n",
        "import yaml\nyaml.load(t, Loader=other.CSafeLoader)\n",
        "import yaml\nyaml.load(t, Loader=SafeLoader)\n",
        "import yaml as y\ny.unsafe_load(t)\n",
        "import yaml\nyaml.full_load(t)\n",
        "import yaml\nyaml.load_all(t, Loader=yaml.SafeLoader)\n",
        "from yaml import load\n",
        "from yaml import FullLoader\n",
        "from yaml import *\n",
        "import yaml\nf = yaml.load\n",
        "import yaml\nyaml.add_constructor('!x', f)\n",
    ],
)
def test_the_yaml_lint_catches_unsafe_use(source: str) -> None:
    assert yaml_violations(source)


@pytest.mark.parametrize(
    "source",
    [
        "import yaml\nyaml.safe_load(t)\n",
        "import yaml\nyaml.load(t, Loader=yaml.CSafeLoader)\n",
        "import yaml\nyaml.load(t, yaml.SafeLoader)\n",
        "import yaml as y\ny.load(t, Loader=y.SafeLoader)\n",
    ],
)
def test_the_yaml_lint_allows_safe_use(source: str) -> None:
    assert yaml_violations(source) == []


def test_yaml_documents_on_both_sides_of_the_c_loader_threshold_parse_alike() -> None:
    small = "".join(f"k{i}: v\n" for i in range(10))
    big = "".join(f"k{i}: v\n" for i in range(parse.YAML_C_LOADER_MAX_INDICATORS + 10))
    assert len(load("yaml", small)) == 10  # type: ignore[arg-type]
    assert len(load("yaml", big)) == parse.YAML_C_LOADER_MAX_INDICATORS + 10  # type: ignore[arg-type]
