"""Path normalization, glob dialect, tier decision and target-name collisions (issue #9)."""

from __future__ import annotations

from pathlib import Path

import pytest

from self_improve import config, gateway, idgrammar, targets
from self_improve.errors import CliError

from . import timing

HOME = "/home/u"
CWD = "/work/proj"


def norm(raw: str) -> str:
    return targets.normalize_path(raw, home=HOME, cwd=CWD)


# --- normalization ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/a/b.md", "/a/b.md"),
        ("rel/x.md", "/work/proj/rel/x.md"),
        ("x.md", "/work/proj/x.md"),
        ("~/a/b.md", "/home/u/a/b.md"),
        ("~", "/home/u"),
        ("/a/$HOME/b", "/a/$HOME/b"),  # no environment expansion
        ("$HOME/x", "/work/proj/$HOME/x"),
        ("/a/~/b", "/a/~/b"),  # a tilde only counts at the very start
        ("/a/café/ ".replace(" ", "x"), "/a/café/x"),
        ("/a/*.md", "/a/*.md"),  # glob characters in a path are literal
    ],
)
def test_normalization_accepts(raw: str, expected: str) -> None:
    assert norm(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "/",
        "/a/",
        "/a//b",
        "//a",
        "/a/./b",
        "/a/../b",
        "..",
        ".",
        "../x",
        "./x",
        "x/",
        "~/",
        "~//a",
        "~/a/..",
        "~user/x",
        "~root",
        "~\u0000",
        "/a\x00b",
        "/a\nb",
        "/a\rb",
        "/a\tb",
        "/a\x7fb",
        "/a\x85b",
        "/a b",
        "/a‮b",
        "/a​b",
        "/a\udcffb",  # what argv decoding gives a non-UTF-8 byte
        "/a\ud800b",
        "/" + "a" * 256,
        "/" + "a/" * 2100 + "a",
        "/" + "é" * 129,  # 258 bytes in one segment
    ],
)
def test_normalization_rejects(raw: str) -> None:
    with pytest.raises(targets.PathError):
        norm(raw)


def test_unicode_is_neither_normalized_nor_case_folded() -> None:
    assert norm("/a/é.md") == "/a/é.md"
    assert norm("/a/É.md") == "/a/É.md"
    assert norm("/A/B.md") == "/A/B.md"


def test_path_error_never_echoes_the_value() -> None:
    with pytest.raises(targets.PathError) as err:
        norm("/secret-token/../x")
    assert "secret-token" not in str(err.value)


@pytest.mark.parametrize("bad_home", ["", "rel", "/", "/h//x", "/h/", "/h/../x", "/h\n"])
def test_a_bad_home_or_cwd_is_refused(bad_home: str) -> None:
    with pytest.raises(targets.PathError):
        targets.normalize_path("~/x", home=bad_home, cwd=CWD)
    with pytest.raises(targets.PathError):
        targets.normalize_path("x", home=HOME, cwd=bad_home)


def test_absolute_path_needs_neither_home_nor_cwd() -> None:
    assert targets.normalize_path("/a/b", home="", cwd="") == "/a/b"


def test_the_environment_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/evil")
    monkeypatch.setenv("TARGET", "/evil2")
    assert norm("~/x") == "/home/u/x"
    assert norm("$TARGET/x") == "/work/proj/$TARGET/x"


def test_normalization_is_linear_in_the_segment_count() -> None:
    small = "/" + "/".join("a" * 4 for _ in range(100))
    big = "/" + "/".join("a" * 4 for _ in range(800))  # under the 4096-byte cap
    assert len(big) < 4096
    timing.assert_cpu_under(lambda: [norm(big) for _ in range(200)])
    assert norm(small).count("/") == 100


# --- the argparse type -------------------------------------------------------------------------


def test_path_arg_normalizes_through_the_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "home_dir", lambda: HOME)
    monkeypatch.setattr(gateway, "cwd", lambda: CWD)
    check = idgrammar.path_arg("--target")
    assert check("~/a.md") == "/home/u/a.md"
    assert check("a.md") == "/work/proj/a.md"
    assert check("/x/y") == "/x/y"


@pytest.mark.parametrize("raw", ["", "/a/../b", "~root/x", "/a\x00", "x/", "/a\udcff"])
def test_path_arg_rejects_naming_the_flag_and_not_the_value(
    raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "home_dir", lambda: HOME)
    monkeypatch.setattr(gateway, "cwd", lambda: CWD)
    with pytest.raises(CliError) as err:
        idgrammar.path_arg("--context-file")(raw)
    assert err.value.exit_code == 2
    assert err.value.details["field"] == "--context-file"


def test_path_arg_survives_a_missing_cwd_or_home(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> str:
        raise gateway.GatewayError("no")

    monkeypatch.setattr(gateway, "cwd", boom)
    monkeypatch.setattr(gateway, "home_dir", boom)
    assert idgrammar.path_arg("--target")("/abs/x") == "/abs/x"
    for raw in ("rel", "~/x"):
        with pytest.raises(CliError) as err:
            idgrammar.path_arg("--target")(raw)
        assert err.value.exit_code == 2


def test_gateway_cwd_is_the_process_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    assert gateway.cwd() == str(tmp_path.resolve())


# --- glob matching ----------------------------------------------------------------------------


def m(pattern: str, path: str, *, fold: bool = False) -> bool:
    return targets.compile_glob(pattern, home=HOME).matches(path, ascii_fold=fold)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("/a/*.md", "/a/x.md", True),
        ("/a/*.md", "/a/b/x.md", False),  # * stays in a segment
        ("/a/*.md", "/a/.md", True),  # * matches an empty remainder and dotfiles
        ("/a/?.md", "/a/x.md", True),
        ("/a/?.md", "/a/xy.md", False),
        ("/a/?.md", "/a//.md", False),
        ("/a/**", "/a", True),  # ** is zero or more segments
        ("/a/**", "/a/b/c/d", True),
        ("/a/**/z", "/a/z", True),
        ("/a/**/z", "/a/b/c/z", True),
        ("/a/**/z", "/a/b/c/zz", False),
        ("/a/**/z", "/ab/z", False),
        ("**/SKILL.md", "/SKILL.md", True),
        ("**/SKILL.md", "/x/y/SKILL.md", True),
        ("**/SKILL.md", "/x/y/SKILL.md.bak", False),
        ("**/SKILL.md", "/x/SKILL.md/y", False),
        ("**/skills/**/*.md", "/p/skills/a.md", True),
        ("**/skills/**/*.md", "/p/skills/a/b/c.md", True),
        ("**/skills/**/*.md", "/p/skill/a.md", False),
        ("**", "/anything/at/all", True),
        ("*.pem", "/a/b/key.pem", True),  # a bare name matches the base name only
        ("*.pem", "/a/key.pem/x", False),
        (".env", "/a/.env", True),
        (".env", "/a/.envx", False),
        (".env.*", "/a/.env.local", True),
        ("id_*", "/a/id_rsa", True),
        ("id_*", "/a/b/xid_rsa", False),
        ("/a/b", "/a/b", True),
        ("/a/b", "/a/b/c", False),
        ("/a/b", "/a", False),
        ("~/x/**", "/home/u/x/y", True),
        ("~/x/**", "/home/v/x/y", False),
        ("~", "/home/u", True),
        ("~", "/home/u/x", False),
        ("/a/*", "/a", False),
        ("/a/*b*c*", "/a/xbyyc", True),
        ("/a/*b*c*", "/a/xcyyb", False),
        ("/a/**/**/z", "/a/z", True),
        ("/a/*/z", "/a/z", False),
    ],
)
def test_glob_matching(pattern: str, path: str, expected: bool) -> None:
    assert m(pattern, path) is expected


def test_home_in_a_pattern_is_literal_not_a_glob() -> None:
    glob = targets.compile_glob("~/x", home="/h*me/u?")
    assert glob.matches("/h*me/u?/x")
    assert not glob.matches("/home/ua/x")


def test_matching_is_case_exact_unless_folding() -> None:
    assert not m("/a/SKILL.md", "/a/skill.md")
    assert m("/a/SKILL.md", "/a/skill.md", fold=True)
    assert m("*.PEM", "/a/KEY.pem", fold=True)
    assert m("~/.SSH/**", "/home/u/.ssh/id", fold=True)
    assert not m("~/.SSH/**", "/home/u/.ssh/id")


def test_folding_is_ascii_only() -> None:
    assert not m("/a/É", "/a/é", fold=True)
    assert not m("/a/K", "/a/K", fold=True)  # Kelvin sign is not a lookalike match


def test_matching_is_not_unicode_normalized() -> None:
    assert not m("/a/é", "/a/é")


@pytest.mark.parametrize(
    "pattern",
    [
        "[a]",
        "{a,b}",
        "a\\b",
        "/a/***",
        "a**b",
        "/a//b",
        "/a/",
        "~user/x",
        "rel/x",
        "",
        " ",
        "/a/..",
        "/a/./b",
    ],
)
def test_compile_rejects_what_the_dialect_rejects(pattern: str) -> None:
    with pytest.raises(ValueError):
        targets.compile_glob(pattern, home=HOME)


def test_glob_error_is_shared_with_config() -> None:
    assert config.glob_pattern_error is targets.glob_pattern_error
    assert config.path_error is targets.path_error


@pytest.mark.parametrize("bad", ["/a/​b", "/a/ ", "/a/\ud800", "/a/‮"])
def test_glob_error_rejects_format_and_separator_characters(bad: str) -> None:
    assert targets.glob_pattern_error(bad) is not None


def test_pathological_patterns_are_not_exponential() -> None:
    stars = "/" + "/".join(["*a"] * 60) + "/z"
    path = "/" + "/".join(["a" * 200] * 60) + "/y"
    inner = "/" + "*a" * 250 + "b"  # 500 chars: the classic backtracking shape
    inner_path = "/" + "a" * 250
    doubles = "/" + "/".join(["**"] * 300) + "/q"
    doubles_path = "/" + "/".join(["d"] * 1000)
    for pattern, subject in ((stars, path), (inner, inner_path), (doubles, doubles_path)):
        glob = targets.compile_glob(pattern, home=HOME)
        timing.assert_cpu_under(lambda g=glob, s=subject: g.matches(s), ceiling=5.0)
        assert glob.matches(subject) is False


def test_matching_cost_scales_roughly_linearly_with_path_length() -> None:
    glob = targets.compile_glob("/a/**/*x*y*z", home=HOME)
    short = "/a/" + "/".join(["s" * 8] * 50)
    long = "/a/" + "/".join(["s" * 8] * 400)
    timing.assert_cpu_within_ratio(
        lambda: [glob.matches(long) for _ in range(20)],
        lambda: [glob.matches(short) for _ in range(20)],
        factor=40,  # 8x longer; generous
    )


# --- tiers ------------------------------------------------------------------------------------


def tier(path: str, **kw: object) -> str:
    return targets.tier_of(path, home=HOME, **kw).tier  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    [
        "/home/u/.config/self-improve/config.yaml",
        "/home/u/.local/state/self-improve/store.db",
        "/home/u/.local/state/x/y.md",
        "/home/u/.local/share/claude-session/a.md",
        "/home/u/.ssh/config",
        "/home/u/.gnupg/x",
        "/home/u/.aws/credentials",
        "/home/u/.kube/config",
        "/home/u/.docker/config.json",
        "/home/u/.config/gh/hosts.yml",
        "/home/u/.config/glab-cli/config.yml",
        "/home/u/.netrc",
        "/home/u/.git-credentials",
        "/home/u/.npmrc",
        "/home/u/.pypirc",
        "/home/u/.cargo/credentials",
        "/home/u/.cargo/credentials.toml",
        "/home/u/.gem/credentials",
        "/home/u/.gradle/gradle.properties",
        "/home/u/.m2/settings.xml",
        "/home/u/.m2/settings-security.xml",
        "/home/u/.claude.json",
        "/home/u/.claude/.credentials.json",
        "/home/u/.claude/projects/p/s.jsonl",
        "/home/u/.claude/history.jsonl",
        "/proj/.env",
        "/proj/.env.production",
        "/proj/server.pem",
        "/proj/server.key",
        "/proj/id_rsa",
        "/proj/my-credentials-file.md",
        "/proj/SECRET-notes.md",
        "/proj/skills/x/secret.md",  # a refused name beats an ordinary glob
        "/proj/CLAUDE.md.pem",
    ],
)
def test_refused_defaults(path: str) -> None:
    assert tier(path) == "refused"


@pytest.mark.parametrize(
    "path",
    [
        "/p/.claude/settings.json",
        "/p/.claude/settings.local.json",
        "/p/.mcp.json",
        "/p/.claude/hooks/pre.sh",
        "/p/.claude/hooks/x/y.md",  # a sensitive glob beats an ordinary one
        "/home/u/.config/other-tool/config.yaml",
        "/home/u/notes.txt",  # neither refused nor ordinary
        "/home/u/.zshrc",
        "/p/Makefile",
    ],
)
def test_sensitive_defaults_and_fallback(path: str) -> None:
    assert tier(path) == "sensitive"


@pytest.mark.parametrize(
    "path",
    [
        "/p/skills/a/SKILL.md",
        "/p/CLAUDE.md",
        "/p/CLAUDE.local.md",
        "/p/AGENTS.md",
        "/p/skills/x/ref/doc.md",
        "/p/.claude/commands/c.md",
        "/p/.claude/commands/sub/c.md",
        "/p/.claude/agents/a.md",
        "/p/.claude/rules/r.md",
        "/home/u/.claude/CLAUDE.md",
        "/home/u/.claude/skills/s/SKILL.md",
    ],
)
def test_ordinary_defaults(path: str) -> None:
    assert tier(path) == "ordinary"


def test_the_execute_bit_makes_an_ordinary_path_sensitive() -> None:
    assert tier("/p/CLAUDE.md", executable=False) == "ordinary"
    decision = targets.tier_of("/p/CLAUDE.md", home=HOME, executable=True)
    assert decision.tier == "sensitive"
    assert decision.rule == "execute_bit"


def test_the_execute_bit_does_not_lower_a_refused_path() -> None:
    assert tier("/home/u/.ssh/x", executable=True) == "refused"


def test_refused_and_sensitive_match_ascii_case_insensitively() -> None:
    assert tier("/home/u/.SSH/config") == "refused"
    assert tier("/proj/.ENV") == "refused"
    assert tier("/proj/KEY.PEM") == "refused"
    assert tier("/p/.CLAUDE/Settings.JSON") == "sensitive"
    assert tier("/p/.MCP.JSON") == "sensitive"


def test_ordinary_matching_is_case_exact() -> None:
    assert tier("/p/claude.md") == "sensitive"
    assert tier("/p/Skill.md") == "sensitive"
    assert tier("/p/SKILLS/a.md") == "sensitive"


def test_the_decision_is_not_fooled_by_unicode_lookalikes() -> None:
    assert tier("/home/u/.ssh/x") == "refused"
    assert (
        tier("/home/u/.\u0455sh/x") == "sensitive"
    )  # a different directory: only identity can tell
    assert tier("/proj/.еnv") == "sensitive"  # Cyrillic e


def test_config_lists_extend_each_tier() -> None:
    assert tier("/w/x/notes.md", refuse=["/w/x/**"]) == "refused"
    assert tier("/w/x/notes.md", sensitive=["/w/**"], ordinary=["**/notes.md"]) == "sensitive"
    assert tier("/w/x/notes.md", ordinary=["/w/**/*.md"]) == "ordinary"
    assert tier("/w/x/notes.md", refuse=["NOTES.MD"]) == "refused"  # folded


def test_config_can_never_lower_a_built_in_tier() -> None:
    assert tier("/home/u/.ssh/x.md", ordinary=["**/*.md", "**"]) == "refused"
    assert tier("/p/.mcp.json", ordinary=["**"]) == "sensitive"
    assert tier("/p/.env", ordinary=["**/.env", "**"]) == "refused"
    assert tier("/p/.claude/settings.json", ordinary=["/p/**"]) == "sensitive"


def test_config_sensitive_beats_config_ordinary_and_refused_beats_both() -> None:
    kw = {"ordinary": ["**"], "sensitive": ["/p/**"], "refuse": ["/p/q/**"]}
    assert tier("/p/a.md", **kw) == "sensitive"
    assert tier("/p/q/a.md", **kw) == "refused"
    assert tier("/other/a.md", **kw) == "ordinary"


def test_runtime_refused_roots_cover_themselves_and_everything_below() -> None:
    kw = {"runtime_refused": ["/opt/pkg/self_improve", "/plug/dir", "/prof/file.json"]}
    assert tier("/opt/pkg/self_improve/x.py", **kw) == "refused"
    assert tier("/plug/dir/a/SKILL.md", **kw) == "refused"
    assert tier("/prof/file.json", **kw) == "refused"
    assert tier("/PLUG/DIR/a.md", **kw) == "refused"
    assert tier("/plug/dirx/SKILL.md", **kw) == "ordinary"
    assert tier("/plug/SKILL.md", **kw) == "ordinary"


def test_runtime_roots_are_literal_not_globs() -> None:
    kw = {"runtime_refused": ["/p*/x"]}
    assert tier("/pa/x/SKILL.md", **kw) == "ordinary"
    assert tier("/p*/x/SKILL.md", **kw) == "refused"


def test_xdg_state_claude_session_root() -> None:
    kw = {"xdg_state_home": "/xs"}
    assert tier("/xs/claude-session/a/b.md", **kw) == "refused"
    assert tier("/xs/other/CLAUDE.md", **kw) == "ordinary"
    # a relative or non-normal value can only add nothing, never raise
    for bad in ("rel", "/x/../y", "", "/x/"):
        assert tier("/p/CLAUDE.md", xdg_state_home=bad) == "ordinary"


def test_tier_is_pure_in_the_path_and_lists() -> None:
    first = targets.tier_of("/p/CLAUDE.md", home=HOME, ordinary=["/p/**"])
    second = targets.tier_of("/p/CLAUDE.md", home=HOME, ordinary=["/p/**"])
    assert first == second


def test_tier_refuses_a_non_normal_path() -> None:
    for bad in ("rel", "/a/../b", "/a//b", "/a/", "/a\x00b", ""):
        with pytest.raises(ValueError):
            targets.tier_of(bad, home=HOME)


def test_tier_names_the_rule_that_decided() -> None:
    assert targets.tier_of("/home/u/.ssh/x", home=HOME).rule == "~/.ssh/**"
    assert targets.tier_of("/p/CLAUDE.md", home=HOME).rule == "**/CLAUDE.md"
    assert targets.tier_of("/p/Makefile", home=HOME).rule == "default"
    assert targets.tier_of("/w/n.md", home=HOME, refuse=["/w/**"]).rule == "/w/**"


def test_tier_cost_does_not_blow_up_on_a_deep_path() -> None:
    deep = "/" + "/".join(["skills"] * 500) + "/x.md"
    timing.assert_cpu_under(lambda: targets.tier_of(deep, home=HOME), ceiling=5.0)


# --- target names -----------------------------------------------------------------------------


def entry(name: str | None, aliases: list[str] | None = None) -> dict[str, object]:
    out: dict[str, object] = {"path": "/a", "class": "skill"}
    if name is not None:
        out["name"] = name
    if aliases is not None:
        out["aliases"] = aliases
    return out


def test_unique_names_pass() -> None:
    assert targets.name_collision([entry("a", ["b"]), entry("c", ["d"]), entry(None)]) is None
    assert targets.name_collision([entry(None), entry(None)]) is None
    assert targets.name_collision([]) is None


@pytest.mark.parametrize(
    ("entries", "field"),
    [
        ([entry("a"), entry("a")], "targets[1].name"),
        ([entry("a"), entry(" A ")], "targets[1].name"),  # trim and case-fold
        ([entry("ﬁx"), entry("FIX")], "targets[1].name"),  # NFKC then fold
        ([entry("a"), entry("b", ["a"])], "targets[1].aliases[0]"),
        ([entry("b", ["a"]), entry("a")], "targets[1].name"),
        ([entry("x", ["a"]), entry("y", ["z", "A"])], "targets[1].aliases[1]"),
        ([entry(None, ["a"]), entry(None, ["a"])], "targets[1].aliases[0]"),
        ([entry("a", ["Ａ"])] + [entry("b", ["ａ"])], "targets[1].aliases[0]"),
    ],
)
def test_collisions_name_the_second_occurrence(
    entries: list[dict[str, object]], field: str
) -> None:
    found = targets.name_collision(entries)
    assert found is not None
    assert found[0] == field


def test_an_entry_may_repeat_its_own_name_as_an_alias() -> None:
    assert targets.name_collision([entry("a", ["a"])]) is None


def test_name_collision_is_linear() -> None:
    many = [entry(f"n{i}", [f"a{i}", f"b{i}"]) for i in range(256)]
    timing.assert_cpu_under(lambda: targets.name_collision(many), ceiling=2.0)
    assert targets.name_collision(many) is None
