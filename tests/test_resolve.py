"""Target resolution: a flag or a ``targets`` hint to one opened, tiered file (issue #12).

Everything runs in temporary directories; the autouse fixture points the gateway home at a private
tree and ``XDG_STATE_HOME`` below it. Nothing here touches the real home or state directory.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from self_improve import config, gateway, resolve, secrets, targets
from self_improve.errors import CliError


@pytest.fixture
def home(isolated_environment: Path) -> Path:
    return isolated_environment


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "work"
    base.mkdir()
    monkeypatch.setattr(gateway, "cwd", lambda: str(base))
    return base


def make(path: Path, text: str = "hello\n", mode: int = 0o644) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return str(path)


def cfg_with(**sections: Any) -> config.Config:
    return config.Config(data=config._finish(dict(sections)))


def ctx_for(entries: list[dict[str, Any]] | None = None, **sections: Any) -> resolve.TargetContext:
    if entries is not None:
        sections["targets"] = entries
    return resolve.build_context(cfg_with(**sections))


def refusal_rule(call: Any, *args: Any, **kwargs: Any) -> str:
    with pytest.raises(CliError) as caught:
        call(*args, **kwargs)
    assert caught.value.details["reason"] == "refused_target", caught.value.details
    return str(caught.value.details["rule"])


# --- the --target flag ---------------------------------------------------------------------------


def test_flag_relative_path_is_joined_to_the_working_directory(work: Path) -> None:
    make(work / "CLAUDE.md")
    got = resolve.resolve_flag(ctx_for(), "CLAUDE.md")
    assert got.path == str(work / "CLAUDE.md")
    assert (got.source, got.entry_index, got.target_class) == ("flag", None, None)
    assert (got.tier, got.rule) == ("ordinary", "ordinary_default")
    assert got.opened.data == b"hello\n"


def test_flag_tilde_is_the_password_database_home_not_the_environment(
    home: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(home / "proj" / "CLAUDE.md")
    monkeypatch.setenv("HOME", str(work))
    assert resolve.resolve_flag(ctx_for(), "~/proj/CLAUDE.md").path == str(
        home / "proj" / "CLAUDE.md"
    )


@pytest.mark.parametrize(
    "raw", ["", "../x/CLAUDE.md", "./CLAUDE.md", "a//b", "a/", "~root/x", "a‮b", "a\x00b"]
)
def test_flag_that_is_not_normal_is_a_usage_error_that_never_echoes_it(
    work: Path, raw: str
) -> None:
    with pytest.raises(CliError) as caught:
        resolve.resolve_flag(ctx_for(), raw)
    assert caught.value.exit_code == 2
    assert caught.value.details["field"] == "--target"
    assert raw.strip("\x00") not in caught.value.text() or raw == ""


def test_flag_does_not_expand_variables(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_DIR", str(work))
    make(work / "$SECRET_DIR" / "CLAUDE.md")
    assert resolve.resolve_flag(ctx_for(), "$SECRET_DIR/CLAUDE.md").path.endswith(
        "/$SECRET_DIR/CLAUDE.md"
    )


def test_flag_in_the_refused_tier_is_refused_before_any_open(home: Path, work: Path) -> None:
    # The file does not exist: a refused path says so by its rule, not by ``missing``.
    assert refusal_rule(resolve.resolve_flag, ctx_for(), "~/.ssh/config") == "ssh_dir"
    assert refusal_rule(resolve.resolve_flag, ctx_for(), "x/.env") == "env_file"


def test_flag_pattern_refusals_follow_the_config_lists(work: Path) -> None:
    make(work / "CLAUDE.md")
    ctx = ctx_for(refuse_paths=["/**/CLAUDE.md"])
    assert refusal_rule(resolve.resolve_flag, ctx, "CLAUDE.md") == "config_refused"


def test_flag_executable_file_is_sensitive_through_the_open_bit(work: Path) -> None:
    make(work / "CLAUDE.md", mode=0o755)
    got = resolve.resolve_flag(ctx_for(), "CLAUDE.md")
    assert (got.tier, got.rule) == ("sensitive", "execute_bit")


def test_flag_unknown_file_defaults_to_sensitive(work: Path) -> None:
    make(work / "notes.txt")
    got = resolve.resolve_flag(ctx_for(), "notes.txt")
    assert (got.tier, got.rule) == ("sensitive", "default")


def test_flag_symlink_leaf_and_ancestor_are_refused(work: Path) -> None:
    make(work / "real" / "CLAUDE.md")
    (work / "link.md").symlink_to(work / "real" / "CLAUDE.md")
    (work / "dirlink").symlink_to(work / "real")
    assert refusal_rule(resolve.resolve_flag, ctx_for(), "link.md") == "symlink"
    assert refusal_rule(resolve.resolve_flag, ctx_for(), "dirlink/CLAUDE.md") == "symlink"


def test_flag_plugin_cache_is_refused_with_its_own_reason(home: Path, work: Path) -> None:
    path = make(home / ".claude" / "plugins" / "cache" / "m" / "p" / "1.0" / "SKILL.md")
    with pytest.raises(CliError) as caught:
        resolve.resolve_flag(ctx_for(), path)
    assert caught.value.details["reason"] == "plugin_cache"


def test_runtime_roots_are_refused(home: Path, work: Path, tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    profile = make(tmp_path / "profile.yaml")
    inside = make(plugins / "skills" / "x" / "SKILL.md")
    ctx = ctx_for(draft={"plugin_dirs": [str(plugins)], "permission_profile": profile})
    assert refusal_rule(resolve.resolve_flag, ctx, inside) == "runtime_root"
    assert refusal_rule(resolve.resolve_flag, ctx, profile) == "runtime_root"
    package = os.path.dirname(os.path.realpath(targets.__file__))
    assert refusal_rule(resolve.resolve_flag, ctx, package + "/targets.py") == "runtime_root"


def test_a_tilde_plugin_dir_is_expanded_from_the_password_database_home(
    home: Path, work: Path
) -> None:
    inside = make(home / "pl" / "SKILL.md")
    ctx = ctx_for(draft={"plugin_dirs": ["~/pl"]})
    assert refusal_rule(resolve.resolve_flag, ctx, inside) == "runtime_root"


def test_xdg_state_home_adds_a_refusal_only_when_absolute(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg = tmp_path / "xdg"
    inside = make(xdg / "claude-session" / "CLAUDE.md")
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
    assert refusal_rule(resolve.resolve_flag, ctx_for(), inside) == "xdg_claude_session"
    monkeypatch.setenv("XDG_STATE_HOME", "relative/state")
    assert resolve.resolve_flag(ctx_for(), inside).tier == "ordinary"
    monkeypatch.delenv("XDG_STATE_HOME")
    assert resolve.resolve_flag(ctx_for(), inside).tier == "ordinary"


def test_an_unusable_home_fails_closed(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make(work / "CLAUDE.md")
    monkeypatch.setattr(gateway, "home_dir", lambda: "relative/home")
    assert refusal_rule(resolve.build_context, cfg_with()) == "tier_input_invalid"


def test_the_secret_screen_is_the_callers_job(work: Path) -> None:
    text = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"
    make(work / "CLAUDE.md", text)
    got = resolve.resolve_flag(ctx_for(), "CLAUDE.md")
    assert got.opened.target is not None
    hit = secrets.screen(got.opened.target.text, env={}, mask_env=[], home=gateway.home_dir())
    assert hit is not None


def test_results_cannot_be_upgraded(work: Path) -> None:
    make(work / "CLAUDE.md")
    got = resolve.resolve_flag(ctx_for(), "CLAUDE.md")
    with pytest.raises(AttributeError):
        got.tier = "ordinary"  # type: ignore[misc]


# --- hint resolution through targets ---------------------------------------------------------


def entry(path: str, cls: str = "instructions_file", **kw: Any) -> dict[str, Any]:
    return {"path": path, "class": cls, **kw}


def hinted(
    ctx: resolve.TargetContext, hint: str | None, cls: str = "instructions_file"
) -> resolve.Resolved | resolve.Unresolved:
    return resolve.resolve_hint(ctx, cls, hint)


def test_hint_matches_name_alias_and_base_name(work: Path) -> None:
    path = make(work / "proj" / "CLAUDE.md")
    ctx = ctx_for([entry(path, name="Main", aliases=["primary"])])
    for hint in ("main", "PRIMARY", "  claude.md  "):
        got = hinted(ctx, hint)
        assert isinstance(got, resolve.Resolved), hint
        assert (got.path, got.source, got.entry_index) == (path, "config", 0)
        assert got.target_class == "instructions_file"


def test_hint_compares_after_nfkc_and_casefold(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    ctx = ctx_for([entry(path, name="Straße")])
    for hint in ("STRASSE", "straße", "ＳＴＲＡＳＳＥ"):
        assert isinstance(hinted(ctx, hint), resolve.Resolved), hint


def test_hint_class_must_match(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    ctx = ctx_for([entry(path, name="main")])
    assert hinted(ctx, "main", "config") == resolve.Unresolved("no_match")


@pytest.mark.parametrize(
    ("hint", "reason"),
    [
        (None, "no_hint"),
        ("", "no_hint"),
        ("   ", "no_hint"),
        ("ma\x00in", "no_hint"),
        ("ma‮in", "no_hint"),
        ("x" * 5000, "no_hint"),
        ("nothing", "no_match"),
        ("../CLAUDE.md", "no_match"),
        ("/etc/passwd", "no_match"),
        ("~/.ssh/id_rsa", "no_match"),
        ("$HOME", "no_match"),
    ],
)
def test_hints_that_name_nothing_are_unresolved_with_a_fixed_reason(
    work: Path, hint: str | None, reason: str
) -> None:
    ctx = ctx_for([entry(make(work / "CLAUDE.md"), name="main")])
    assert hinted(ctx, hint) == resolve.Unresolved(reason)


def test_a_hint_is_never_used_as_a_path(work: Path) -> None:
    make(work / "other.md")
    ctx = ctx_for([entry(make(work / "CLAUDE.md"), name="main")])
    assert hinted(ctx, str(work / "other.md")) == resolve.Unresolved("no_match")


def test_two_entries_with_one_base_name_are_ambiguous(work: Path) -> None:
    a = make(work / "a" / "CLAUDE.md")
    b = make(work / "b" / "CLAUDE.md")
    ctx = ctx_for([entry(a), entry(b)])
    assert hinted(ctx, "CLAUDE.md") == resolve.Unresolved("ambiguous")


def test_a_path_listed_by_two_entries_is_ambiguous(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    ctx = ctx_for([entry(path, name="a"), entry(path, name="b")])
    assert isinstance(hinted(ctx, "a"), resolve.Resolved)
    assert hinted(ctx, "CLAUDE.md") == resolve.Unresolved("ambiguous")


def test_name_of_one_entry_and_base_name_of_another_is_ambiguous(work: Path) -> None:
    a = make(work / "a" / "CLAUDE.md", "a\n")
    b = make(work / "b" / "other.md", "b\n")
    ctx = ctx_for([entry(a), entry(b, name="claude.md")])
    assert hinted(ctx, "claude.md") == resolve.Unresolved("ambiguous")


def test_a_config_entry_never_lowers_a_tier(home: Path, work: Path) -> None:
    make(home / ".ssh" / "notes.md")
    ctx = ctx_for([entry("~/.ssh/notes.md", name="notes")])
    with pytest.raises(CliError) as caught:
        hinted(ctx, "notes")
    assert caught.value.details["rule"] == "ssh_dir"


def test_a_symlinked_configured_target_is_refused(work: Path) -> None:
    real = make(work / "real" / "CLAUDE.md")
    (work / "CLAUDE.md").symlink_to(real)
    ctx = ctx_for([entry(str(work / "CLAUDE.md"), name="main")])
    with pytest.raises(CliError) as caught:
        hinted(ctx, "main")
    assert caught.value.details["rule"] == "symlink"


def test_a_configured_target_that_is_gone_is_refused_missing(work: Path) -> None:
    ctx = ctx_for([entry(str(work / "gone.md"), name="main")])
    with pytest.raises(CliError) as caught:
        hinted(ctx, "main")
    assert caught.value.details["rule"] == "missing"


def test_a_tilde_config_path_is_expanded_and_dollar_is_not(home: Path, work: Path) -> None:
    make(home / "docs" / "CLAUDE.md")
    ctx = ctx_for([entry("~/docs/CLAUDE.md", name="main"), entry("/x/$HOME/CLAUDE.md", name="v")])
    assert ctx.entries[0].path == str(home / "docs" / "CLAUDE.md")
    assert ctx.entries[1].path == "/x/$HOME/CLAUDE.md"
    got = hinted(ctx, "main")
    assert isinstance(got, resolve.Resolved)
    assert got.path == str(home / "docs" / "CLAUDE.md")


def test_the_size_caps_apply_after_tilde_expansion(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_home = "/" + "/".join(["a" * 200] * 12)
    monkeypatch.setattr(gateway, "home_dir", lambda: long_home)
    short_enough = "~/" + "/".join(["b" * 200] * 12)
    assert len(short_enough) < targets.MAX_PATH_BYTES  # accepted by the config loader
    with pytest.raises(CliError) as caught:
        ctx_for([entry(short_enough, name="main")])
    assert caught.value.details["reason"] == "config_invalid"
    assert caught.value.details["field"] == "targets[0].path"


# --- skill directories -----------------------------------------------------------------------


def skill_ctx(*dirs: Path) -> resolve.TargetContext:
    return ctx_for([entry(str(d), "skill") for d in dirs])


def test_skill_directory_entry_matches_a_hint_when_skill_md_exists(work: Path) -> None:
    skills = work / "skills"
    make(skills / "my-skill" / "SKILL.md")
    got = hinted(skill_ctx(skills), "my-skill", "skill")
    assert isinstance(got, resolve.Resolved)
    assert got.path == str(skills / "my-skill" / "SKILL.md")
    assert got.target_class == "skill"


def test_skill_directory_without_the_file_is_unresolved(work: Path) -> None:
    (work / "skills" / "my-skill").mkdir(parents=True)
    assert hinted(skill_ctx(work / "skills"), "my-skill", "skill") == resolve.Unresolved("no_match")


@pytest.mark.parametrize("hint", ["My-Skill", "my_skill", "-skill", "a" * 65, "a/b", "..", "."])
def test_skill_hint_that_fails_the_name_grammar_never_reaches_the_file_system(
    work: Path, hint: str
) -> None:
    make(work / "skills" / "my-skill" / "SKILL.md")
    make(work / "skills" / "My-Skill" / "SKILL.md")
    assert hinted(skill_ctx(work / "skills"), hint, "skill") == resolve.Unresolved("no_match")


def test_skill_in_two_configured_directories_is_ambiguous(work: Path) -> None:
    make(work / "one" / "dup" / "SKILL.md")
    make(work / "two" / "dup" / "SKILL.md")
    ctx = skill_ctx(work / "one", work / "two")
    assert hinted(ctx, "dup", "skill") == resolve.Unresolved("ambiguous")


def test_skill_file_that_is_a_symlink_matches_then_is_refused(work: Path) -> None:
    real = make(work / "elsewhere" / "SKILL.md")
    (work / "skills" / "evil").mkdir(parents=True)
    (work / "skills" / "evil" / "SKILL.md").symlink_to(real)
    with pytest.raises(CliError) as caught:
        hinted(skill_ctx(work / "skills"), "evil", "skill")
    assert caught.value.details["rule"] == "symlink"


def test_a_directory_skill_entry_is_never_matched_by_its_own_names(work: Path) -> None:
    (work / "skills").mkdir()
    ctx = ctx_for([entry(str(work / "skills"), "skill", name="mine", aliases=["other"])])
    for hint in ("skills", "mine", "other"):
        assert hinted(ctx, hint, "skill") == resolve.Unresolved("no_match"), hint


def test_directory_entry_name_and_inner_skill_resolve_to_the_inner_file(work: Path) -> None:
    make(work / "skills" / "skills" / "SKILL.md")
    ctx = ctx_for([entry(str(work / "skills"), "skill", name="skills")])
    got = hinted(ctx, "skills", "skill")
    assert isinstance(got, resolve.Resolved)
    assert got.path == str(work / "skills" / "skills" / "SKILL.md")


def test_file_skill_entry_and_directory_inner_skill_are_ambiguous(work: Path) -> None:
    file_entry = make(work / "single" / "SKILL.md")
    make(work / "dirs" / "dup" / "SKILL.md")
    ctx = ctx_for([entry(file_entry, "skill", name="dup"), entry(str(work / "dirs"), "skill")])
    assert hinted(ctx, "dup", "skill") == resolve.Unresolved("ambiguous")


def test_a_missing_skill_entry_still_matches_by_name(work: Path) -> None:
    ctx = ctx_for([entry(str(work / "gone" / "SKILL.md"), "skill", name="gone")])
    with pytest.raises(CliError):
        hinted(ctx, "gone", "skill")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_an_unreadable_skill_directory_does_not_match_every_hint(work: Path) -> None:
    skills = work / "skills"
    make(skills / "locked" / "SKILL.md")
    ctx = skill_ctx(skills)
    (skills / "locked").chmod(0)
    try:
        assert hinted(ctx, "locked", "skill") == resolve.Unresolved("no_match")
        assert hinted(ctx, "other", "skill") == resolve.Unresolved("no_match")
    finally:
        (skills / "locked").chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_a_skill_entry_that_cannot_be_stat_ed_does_not_match_by_name(work: Path) -> None:
    locked = work / "locked"
    make(locked / "mine" / "SKILL.md")
    ctx = ctx_for([entry(str(locked / "mine"), "skill", name="named")])
    locked.chmod(0)
    try:
        for hint in ("mine", "named"):
            assert hinted(ctx, hint, "skill") == resolve.Unresolved("no_match")
    finally:
        locked.chmod(0o755)


def test_the_hint_length_cap_follows_the_schema(work: Path) -> None:
    ctx = ctx_for([entry(make(work / "CLAUDE.md"), name="a" * 200)])
    assert isinstance(hinted(ctx, "a" * 200), resolve.Resolved)
    assert hinted(ctx, "a" * 201) == resolve.Unresolved("no_hint")


def test_no_code_path_passes_the_hint_to_the_file_system(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills = work / "skills"
    make(skills / "my-skill" / "SKILL.md")
    ctx = skill_ctx(skills)
    stats: list[str] = []
    opens: list[str] = []
    real_stat, real_open = gateway.stat_follow, targets.safe_open

    def spy_stat(path: str, *args: Any, **kwargs: Any) -> Any:
        stats.append(path)
        return real_stat(path, *args, **kwargs)

    def spy_open(path: str, *args: Any, **kwargs: Any) -> Any:
        opens.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(gateway, "stat_follow", spy_stat)
    monkeypatch.setattr(targets, "safe_open", spy_open)
    for hint in ("My-Skill", "my_skill", "a/b", "..", "../x", "/etc/passwd", "~/x", "a" * 65):
        assert hinted(ctx, hint, "skill") == resolve.Unresolved("no_match")
    assert not any(
        hint in p for p in stats + opens for hint in ("My-Skill", "my_skill", "passwd", "a" * 65)
    )
    assert not any(".." in p.split("/") or "a/b" in p for p in stats + opens)
    stats.clear()
    got = hinted(ctx, "my-skill", "skill")
    assert isinstance(got, resolve.Resolved)
    probes = [p for p in stats if "my-skill" in p]
    assert probes == [str(skills / "my-skill" / "SKILL.md")]
    assert opens == [str(skills / "my-skill" / "SKILL.md")]


# --- accept-time recheck ---------------------------------------------------------------------
def test_recheck_requires_the_target_to_still_be_configured(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    ctx = ctx_for([entry(path, name="main")])
    first = hinted(ctx, "main")
    assert isinstance(first, resolve.Resolved)
    cls = "instructions_file"
    ident = first.opened.identity
    again = resolve.recheck(ctx, path, ident, source="config", target_class=cls)
    assert again.opened.identity == ident
    assert (again.source, again.entry_index) == ("config", 0)
    for changed in (ctx_for([]), ctx_for([entry(path, "config", name="main")])):
        rule = refusal_rule(
            resolve.recheck, changed, path, ident, source="config", target_class=cls
        )
        assert rule == "target_unconfigured"


def test_undo_style_recheck_needs_no_entry_but_still_checks_the_file(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    ctx = ctx_for([entry(path, name="main")])
    first = hinted(ctx, "main")
    assert isinstance(first, resolve.Resolved)
    ident = first.opened.identity
    kw: dict[str, Any] = {"source": "config", "target_class": "instructions_file"}
    gone = ctx_for(sensitive_paths=["/**/CLAUDE.md"])
    again = resolve.recheck(gone, path, ident, require_entry=False, **kw)
    assert (again.tier, again.entry_index) == ("sensitive", None)
    assert refusal_rule(resolve.recheck, gone, path, ident, **kw) == "target_unconfigured"
    Path(path).write_text("changed\n")
    with pytest.raises(CliError) as caught:
        resolve.recheck(gone, path, ident, require_entry=False, **kw)
    assert caught.value.details["reason"] == "stale"


def test_recheck_recomputes_the_tier_from_the_current_config(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    first = resolve.resolve_flag(ctx_for(), path)
    ctx = ctx_for(sensitive_paths=["/**/CLAUDE.md"])
    again = resolve.recheck(ctx, path, first.opened.identity, source="flag")
    assert (first.tier, again.tier, again.rule) == ("ordinary", "sensitive", "config_sensitive")
    refused = ctx_for(refuse_paths=["/**/CLAUDE.md"])
    assert refusal_rule(resolve.recheck, refused, path, first.opened.identity, source="flag") == (
        "config_refused"
    )


def test_recheck_of_a_changed_file_is_stale(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    first = resolve.resolve_flag(ctx_for(), path)
    Path(path).write_text("changed\n")
    with pytest.raises(CliError) as caught:
        resolve.recheck(ctx_for(), path, first.opened.identity, source="flag")
    assert caught.value.details["reason"] == "stale"


def test_recheck_with_a_config_source_needs_a_class(work: Path) -> None:
    path = make(work / "CLAUDE.md")
    first = resolve.resolve_flag(ctx_for(), path)
    with pytest.raises(ValueError):
        resolve.recheck(ctx_for([entry(path)]), path, first.opened.identity, source="config")
    with pytest.raises(ValueError):
        resolve.recheck(ctx_for(), path, first.opened.identity, source="elsewhere")


def test_world_writable_ancestor_and_mode_checks_still_apply(work: Path) -> None:
    path = make(work / "CLAUDE.md", mode=0o666)
    assert refusal_rule(resolve.resolve_flag, ctx_for(), path) == "target_world_writable"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o666
