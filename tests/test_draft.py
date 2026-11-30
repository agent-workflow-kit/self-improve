"""Skill preflight, permission profile, launch flags and the launch plan check (issue #24)."""

from __future__ import annotations

import copy
import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from self_improve import config, draft, gateway, statedir
from self_improve.errors import CliError

from . import schemacheck
from .fakes import FakeScript

PLAN_SCHEMA = "pinned/claude-session/cli/exec-dry-run.json"
SESSION = "cs-abcdefgh"


# --- helpers ----------------------------------------------------------------------------------


def make_cfg(**draft_keys: Any) -> config.Config:
    return config.Config(data=config._finish({"draft": draft_keys}))


def reason(exc: pytest.ExceptionInfo[CliError]) -> tuple[int, str | None]:
    return exc.value.exit_code, exc.value.details.get("reason")


def make_plugin(base: Path, name: str, skill: str = "improve", manifest: bool = True) -> Path:
    root = base / name
    (root / "skills" / skill).mkdir(parents=True)
    (root / "skills" / skill / "SKILL.md").write_text("x")
    if manifest:
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}))
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return root


def profile_file(path: Path, text: str, mode: int = 0o644) -> Path:
    """A profile file this user owns and others cannot write (the umask may be looser)."""
    path.write_text(text)
    path.chmod(mode)
    return path


def tidy(root: Path) -> None:
    """Make ``root`` and everything below it pass the tree rules (so only a path rule can
    refuse it)."""
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else 0o644)


@pytest.fixture
def plugins(isolated_environment: Path) -> Path:
    base = isolated_environment / "plugins"
    base.mkdir()
    return base


def preflight(**keys: Any) -> draft.Preflight:
    cfg = make_cfg(**keys)
    return draft.skill_preflight(cfg, draft.check_skill_flag(None, cfg))


def raises_preflight(**keys: Any) -> tuple[int, str | None]:
    with pytest.raises(CliError) as exc:
        preflight(**keys)
    return reason(exc)


# --- the --skill flag -------------------------------------------------------------------------


def test_skill_flag_defaults_to_the_configured_skill() -> None:
    assert draft.check_skill_flag(None, make_cfg()) == "self-improve:improve"


def test_skill_flag_accepts_the_bundled_and_the_configured_skill() -> None:
    cfg = make_cfg(skill="acme:rewrite", skill_marker="m")
    assert draft.check_skill_flag("self-improve:improve", cfg) == "self-improve:improve"
    assert draft.check_skill_flag("acme:rewrite", cfg) == "acme:rewrite"


@pytest.mark.parametrize("value", ["improve", "other:improve", "acme:rewrite", "", ":x", "a:b:c"])
def test_skill_flag_refuses_anything_else_with_field(value: str) -> None:
    with pytest.raises(CliError) as exc:
        draft.check_skill_flag(value, make_cfg())
    assert exc.value.exit_code == 2
    assert exc.value.details["field"] == "--skill"


# --- the skill preflight ----------------------------------------------------------------------


def test_bundled_skill_passes_without_the_directory_rules() -> None:
    pre = preflight()
    assert pre.skill == "self-improve:improve"
    assert pre.plugin_dirs == (draft.bundled_plugin_dir(),)
    assert os.path.isfile(os.path.join(pre.bundled, "skills", "improve", "SKILL.md"))


def test_configured_plugin_is_searched_after_the_bundled_one(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    pre = preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)])
    assert pre.plugin_dirs == (draft.bundled_plugin_dir(), str(root))


def test_missing_skill_is_skill_not_found(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    assert raises_preflight(skill="acme:other", skill_marker="m", plugin_dirs=[str(root)]) == (
        12,
        "skill_not_found",
    )


def test_unknown_plugin_is_skill_not_found() -> None:
    assert raises_preflight(skill="acme:rewrite", skill_marker="m") == (12, "skill_not_found")


def test_skill_file_must_be_a_regular_file(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    skill = root / "skills" / "rewrite" / "SKILL.md"
    skill.unlink()
    skill.mkdir()
    skill.chmod(0o755)
    assert raises_preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)]) == (
        12,
        "skill_not_found",
    )


def path_rule(directory: Path) -> str:
    """The rule that refuses ``directory`` (it must be ``unsafe_plugin_dir``, exit 12), read from
    the message ``unsafe_plugin_dir`` carries: ``(<rule>)``."""
    with pytest.raises(CliError) as exc:
        preflight(plugin_dirs=[str(directory)])
    assert reason(exc) == (12, "unsafe_plugin_dir")
    return exc.value.message.split("(", 1)[1].split(")", 1)[0]


def test_home_itself_is_refused(isolated_environment: Path) -> None:
    tidy(isolated_environment)
    assert path_rule(isolated_environment) == "home"


def test_an_ancestor_of_home_is_refused(isolated_environment: Path) -> None:
    tidy(isolated_environment.parent)
    assert path_rule(isolated_environment.parent) == "home"
    assert raises_preflight(plugin_dirs=["/"]) == (12, "unsafe_plugin_dir")


@pytest.mark.parametrize(
    "sub", [".claude", ".claude/plugins", ".config", ".config/x", ".local/state", ".ssh/y"]
)
def test_inside_a_credential_path_is_refused(isolated_environment: Path, sub: str) -> None:
    target = isolated_environment / sub
    target.mkdir(parents=True, exist_ok=True)
    tidy(target)
    assert path_rule(target) == "credential_path"


def test_containing_a_credential_path_is_refused(isolated_environment: Path) -> None:
    tidy(isolated_environment / ".local")
    assert path_rule(isolated_environment / ".local") == "credential_path"


def test_a_symlinked_parent_into_a_credential_path_is_refused_by_the_realpath_rule(
    isolated_environment: Path, plugins: Path
) -> None:
    inner = isolated_environment / ".claude" / "inner"
    inner.mkdir(parents=True)
    tidy(isolated_environment / ".claude")
    (plugins / "link").symlink_to(isolated_environment / ".claude")
    # the path as written has no protected prefix and no component of the plugin is a symlink
    # (the link is its parent), so only the realpath rule can refuse it
    assert path_rule(plugins / "link" / "inner") == "credential_path"


def test_dotdot_into_a_credential_path_is_refused_by_the_realpath_rule(
    isolated_environment: Path, plugins: Path
) -> None:
    (isolated_environment / ".ssh" / "p").mkdir(parents=True)
    tidy(isolated_environment / ".ssh")
    assert path_rule(plugins / ".." / ".ssh" / "p") == "credential_path"


def test_a_symlinked_home_does_not_hide_a_credential_path(
    isolated_environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (isolated_environment / ".ssh" / "p").mkdir(parents=True)
    tidy(isolated_environment / ".ssh")
    alias = tmp_path / "homelink"
    alias.symlink_to(isolated_environment)
    monkeypatch.setattr(gateway, "home_dir", lambda: str(alias))
    assert path_rule(isolated_environment / ".ssh" / "p") == "credential_path"


def test_protected_places_are_compared_case_and_unicode_insensitively(
    isolated_environment: Path,
) -> None:
    target = isolated_environment / ".SSH" / "plug"
    target.mkdir(parents=True)
    tidy(isolated_environment / ".SSH")
    assert path_rule(target) == "credential_path"
    assert path_rule(Path(str(isolated_environment).upper())) == "home"
    assert draft._key("é") == draft._key("e\u0301")  # NFC and NFD spell one key


def test_other_directories_under_home_are_allowed(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    assert preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)])


def test_missing_plugin_dir_is_unsafe(plugins: Path) -> None:
    assert raises_preflight(plugin_dirs=[str(plugins / "nope")]) == (12, "unsafe_plugin_dir")


def test_group_writable_file_is_refused(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    (root / "skills" / "rewrite" / "SKILL.md").chmod(0o664)
    assert raises_preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)]) == (
        12,
        "unsafe_plugin_dir",
    )


def test_other_writable_directory_is_refused(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    (root / "skills").chmod(0o757)
    assert raises_preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)]) == (
        12,
        "unsafe_plugin_dir",
    )


def test_group_writable_root_is_refused(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    root.chmod(0o775)
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def test_foreign_owner_is_refused(plugins: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    monkeypatch.setattr(gateway, "current_uid", lambda: os.geteuid() + 1)
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def test_symlink_inside_the_plugin_is_refused(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    (root / "link").symlink_to("/etc/passwd")
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def test_fifo_inside_the_plugin_is_refused(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    os.mkfifo(root / "pipe", 0o644)
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def nest(root: Path, levels: int) -> None:
    here = root
    for index in range(levels):
        here = here / f"d{index}"
        here.mkdir()
        here.chmod(0o755)


def test_tree_depth_bound_is_sixteen_levels(plugins: Path) -> None:
    ok = make_plugin(plugins, "deep", "x")
    nest(ok, draft.MAX_PLUGIN_DEPTH)
    assert preflight(plugin_dirs=[str(ok)])
    too = make_plugin(plugins, "deeper", "x")
    nest(too, draft.MAX_PLUGIN_DEPTH + 1)
    with pytest.raises(CliError) as exc:
        preflight(plugin_dirs=[str(too)])
    assert "(too_large)" in exc.value.message


def test_the_entry_bound_stops_a_listing_early(
    plugins: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    monkeypatch.setattr(draft, "MAX_PLUGIN_ENTRIES", 10)
    listed = 0
    real = os.scandir

    class Endless:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def __iter__(self) -> Any:
            nonlocal listed
            while True:
                listed += 1
                yield type("E", (), {"path": f"/nowhere/{listed}"})()

    def scandir(path: Any) -> Any:
        return Endless() if str(path) == str(root) else real(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        with pytest.raises(draft._TooBig):
            list(draft._entries(str(root)))
    assert listed <= 10  # counted as listed, not after the whole directory is in memory


def test_oversize_tree_is_refused(plugins: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    monkeypatch.setattr(draft, "MAX_PLUGIN_ENTRIES", 3)
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def test_configured_plugin_cannot_shadow_the_bundled_name(plugins: Path) -> None:
    shadow = make_plugin(plugins, "self-improve", "improve")
    assert raises_preflight(plugin_dirs=[str(shadow)]) == (12, "unsafe_plugin_dir")


def test_manifest_name_decides_not_the_directory_name(plugins: Path) -> None:
    root = make_plugin(plugins, "innocent", "improve")
    (root / ".claude-plugin" / "plugin.json").write_text('{"name": "self-improve"}')
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def test_two_configured_plugins_with_one_name_are_refused(plugins: Path) -> None:
    one = make_plugin(plugins, "acme", "a")
    other_base = plugins / "other"
    other_base.mkdir()
    two = make_plugin(other_base, "acme", "b")
    with pytest.raises(CliError) as exc:
        preflight(plugin_dirs=[str(one), str(two)])
    assert reason(exc) == (12, "unsafe_plugin_dir")
    assert "(duplicate_plugin_name)" in exc.value.message


def test_the_same_directory_listed_twice_is_kept_once(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    pre = preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root), str(root)])
    assert pre.plugin_dirs == (draft.bundled_plugin_dir(), str(root))
    other = make_plugin(plugins, "beta", "x")
    pre = preflight(
        skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root), str(other), str(root)]
    )
    assert pre.plugin_dirs == (draft.bundled_plugin_dir(), str(root), str(other))


@pytest.mark.parametrize("text", ["{", "[]", '{"name": 5}', '{"name": "a:b"}', '{"x": 1}'])
def test_bad_manifest_is_refused(plugins: Path, text: str) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    (root / ".claude-plugin" / "plugin.json").write_text(text)
    assert raises_preflight(plugin_dirs=[str(root)]) == (12, "unsafe_plugin_dir")


def test_plugin_without_manifest_is_named_after_its_directory(plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite", manifest=False)
    pre = preflight(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)])
    assert pre.plugin_dirs[-1] == str(root)


# --- the version ------------------------------------------------------------------------------


def test_version_ok(fake_script: FakeScript) -> None:
    assert draft.check_version() == (0, 45, 2)


def test_version_too_old(fake_script: FakeScript) -> None:
    fake_script.script("claude-session", "version", {"raw": "claude-session 0.45.1"})
    with pytest.raises(CliError) as exc:
        draft.check_version()
    assert reason(exc) == (12, "claude_session_too_old")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "nonsense",
        "session-audit 0.45.2",
        "claude-session 1.x",
        "claude-session 0.45.2rc1",
        "claude-session 0.45.2.dev1",
        "claude-session 0.45.2+local",
        "claude-session 0.45.2.post1",
        "claude-session 0.45",
    ],
)
def test_version_unparseable_is_claude_session_error(fake_script: FakeScript, raw: str) -> None:
    fake_script.script("claude-session", "version", {"raw": raw})
    with pytest.raises(CliError) as exc:
        draft.check_version()
    assert reason(exc) == (12, "claude_session_error")


def test_version_failure_is_claude_session_error(fake_script: FakeScript) -> None:
    fake_script.fail("claude-session", "version", code=1)
    with pytest.raises(CliError) as exc:
        draft.check_version()
    assert reason(exc) == (12, "claude_session_error")


def test_missing_binary_is_claude_session_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        gateway,
        "run",
        lambda argv, **kw: gateway.CallResult(
            tuple(argv), None, "", "", error="FileNotFoundError: No such file"
        ),
    )
    with pytest.raises(CliError) as exc:
        draft.check_version()
    assert reason(exc) == (12, "claude_session_missing")


# --- the permission profile -------------------------------------------------------------------


def test_bundled_profile_hash_is_the_canonical_json_hash() -> None:
    import hashlib

    import yaml

    path = os.path.join(draft.bundled_plugin_dir(), draft.BUNDLED_PROFILE)
    with open(path, encoding="utf-8") as fh:
        content = yaml.safe_load(fh)
    text = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    expected = hashlib.sha256(text.encode()).hexdigest()
    got = draft.read_profile(path, bundled=draft.bundled_plugin_dir())
    assert got == draft.Profile(path, expected)
    raw = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    assert got.sha256 != raw  # claude-session does not hash the file's bytes


def test_profile_hash_ignores_key_order_and_layout(tmp_path: Path) -> None:
    a = profile_file(tmp_path / "a.yaml", "sandbox: {x: 1}\npermissions:\n  deny: [A]\n")
    b = profile_file(tmp_path / "b.json", '{"permissions": {"deny": ["A"]}, "sandbox": {"x": 1}}')
    assert draft.read_profile(str(a)).sha256 == draft.read_profile(str(b)).sha256


def test_profile_symlink_in_any_component_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    profile_file(real / "p.yaml", "permissions: {}\n")
    (tmp_path / "linkdir").symlink_to(real)
    (real / "link.yaml").symlink_to(real / "p.yaml")
    for path in (tmp_path / "linkdir" / "p.yaml", real / "link.yaml"):
        with pytest.raises(CliError) as exc:
            draft.read_profile(str(path))
        assert reason(exc) == (12, "launch_settings_mismatch")


@pytest.mark.parametrize(
    "text", ["- a\n- b\n", "", "{", "a: !!python/object:os.system x\n", "d: 2026-01-01\n"]
)
def test_profile_that_does_not_parse_to_a_mapping_is_refused(tmp_path: Path, text: str) -> None:
    path = profile_file(tmp_path / "p.yaml", text)
    with pytest.raises(CliError) as exc:
        draft.read_profile(str(path))
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_profile_directory_missing_and_oversize_are_refused(tmp_path: Path) -> None:
    for path in (tmp_path, tmp_path / "missing.yaml"):
        with pytest.raises(CliError):
            draft.read_profile(str(path))
    big = profile_file(tmp_path / "big.yaml", "a: " + "x" * (draft.PROFILE_MAX_BYTES + 10))
    with pytest.raises(CliError):
        draft.read_profile(str(big))


def test_profile_that_is_not_a_regular_file_is_refused(tmp_path: Path) -> None:
    fifo = tmp_path / "p.yaml"
    os.mkfifo(fifo, 0o644)
    with pytest.raises(CliError) as exc:
        draft.read_profile(str(fifo))
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_profile_of_another_owner_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = profile_file(tmp_path / "p.yaml", "a: 1\n")
    assert draft.read_profile(str(path))
    monkeypatch.setattr(gateway, "current_uid", lambda: os.geteuid() + 1)
    with pytest.raises(CliError) as exc:
        draft.read_profile(str(path))
    assert reason(exc) == (12, "launch_settings_mismatch")


@pytest.mark.parametrize("mode", [0o664, 0o646, 0o666, 0o622])
def test_profile_writable_by_others_is_refused(tmp_path: Path, mode: int) -> None:
    path = profile_file(tmp_path / "p.yaml", "a: 1\n", mode)
    with pytest.raises(CliError) as exc:
        draft.read_profile(str(path))
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_profile_modes_without_write_for_others_pass(tmp_path: Path) -> None:
    for mode in (0o600, 0o644, 0o640, 0o444):
        assert draft.read_profile(str(profile_file(tmp_path / f"p{mode}.yaml", "a: 1\n", mode)))


def test_bundled_profile_is_exempt_from_the_owner_and_mode_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundled = draft.bundled_plugin_dir()
    path = os.path.join(bundled, draft.BUNDLED_PROFILE)
    monkeypatch.setattr(gateway, "current_uid", lambda: os.geteuid() + 1)
    assert draft.read_profile(path, bundled=bundled)
    with pytest.raises(CliError):  # the same file is not exempt when not named as bundled
        draft.read_profile(path)


def test_a_symlinked_home_does_not_block_a_home_profile(
    isolated_environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_file(isolated_environment / "p.yaml", "a: 1\n")
    alias = tmp_path / "homelink"
    alias.symlink_to(isolated_environment)
    monkeypatch.setattr(gateway, "home_dir", lambda: str(alias))
    cfg = make_cfg(permission_profile="~/p.yaml")
    pre = draft.skill_preflight(cfg, "self-improve:improve")
    path = draft.profile_path(cfg, pre)
    assert path == str(alias / "p.yaml")
    assert draft.read_profile(path).path == path


def test_a_symlink_below_a_symlinked_home_is_still_refused(
    isolated_environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    profile_file(elsewhere / "p.yaml", "a: 1\n")
    (isolated_environment / "sub").symlink_to(elsewhere)
    alias = tmp_path / "homelink"
    alias.symlink_to(isolated_environment)
    monkeypatch.setattr(gateway, "home_dir", lambda: str(alias))
    with pytest.raises(CliError) as exc:
        draft.read_profile(str(alias / "sub" / "p.yaml"))
    assert reason(exc) == (12, "launch_settings_mismatch")


def canonical(text: str) -> str:
    return draft.canonical_profile_bytes("p.yaml", text.encode()).decode()


def test_profile_yaml_builds_the_tree_claude_session_builds() -> None:
    assert canonical("a: 1:30\n") == '{"a":"1:30"}'  # no base-60 numbers
    assert canonical("a: yes\nb: off\nd: 010\ne: 1_000\ng: .5\n") == (
        '{"a":true,"b":false,"d":8,"e":1000,"g":0.5}'
    )
    assert canonical('a: "Bash(x <<: y)"\n') == '{"a":"Bash(x <<: y)"}'
    assert canonical("# note <<: foo\na: 1\n") == '{"a":1}'
    assert canonical("a: &x [1, 2]\nb: *x\n") == '{"a":[1,2],"b":[1,2]}'


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\na: 2\n",  # duplicate key
        "a: 1\n'a': 2\n",
        "a: !!int 1:30\n",  # a tagged base-60 number
        "a: !!float 1:30.5\n",
        "a: &x {b: 1}\nc:\n  <<: *x\n",  # a real merge key
        "<<: {a: 1}\n",
        "d: 2026-01-01\n",  # timestamps
        "d: !!binary aGk=\n",
        "d: !!set {a, b}\n",
        "1: a\n",  # non-string key
        "a: .inf\n",
        "a: .nan\n",
        "a: " + "[" * 70 + "]" * 70 + "\n",  # nested too deep
        "",
        "- a\n",
    ],
)
def test_profile_yaml_refusals_match_claude_session(text: str) -> None:
    with pytest.raises(CliError) as exc:
        draft.canonical_profile_bytes("p.yaml", text.encode())
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_configured_profile_path_expands_home(isolated_environment: Path) -> None:
    cfg = make_cfg(permission_profile="~/p.yaml")
    pre = draft.skill_preflight(cfg, "self-improve:improve")
    assert draft.profile_path(cfg, pre) == str(isolated_environment / "p.yaml")


# --- the flags --------------------------------------------------------------------------------


def make_launch(**keys: Any) -> draft.Launch:
    cfg = make_cfg(**keys)
    pre = draft.skill_preflight(cfg, draft.check_skill_flag(None, cfg))
    profile = draft.read_profile(draft.profile_path(cfg, pre), bundled=pre.bundled)
    return draft.launch_of(cfg, pre, profile)


def test_start_flags_carry_every_safety_setting() -> None:
    launch = make_launch(model="m1")
    flags = draft.launch_flags(
        launch, prompt_file="/p", input_files=["/i1", "/i2"], proposal_id="sp-aaaaaaaa",
        labels=["k=v"],
    )  # fmt: skip
    text = " ".join(flags)
    for part in (
        "--kind improve --mode headless --reads-third-party --no-implicit-done",
        "--skill self-improve:improve --plugin-dir " + launch.plugin_dirs[0],
        "--prompt-file /p --input-file /i1 --input-file /i2 --cwd session-dir",
        "--permission-profile " + launch.profile.path,
        "--sandbox required",
        "--tools Read --tools Write --tools Bash --tools Skill",
        "--timeout 600s --max-turns 12 --model m1",
        "--label owner=self-improve --label proposal=sp-aaaaaaaa --label k=v",
    ):
        assert part in text
    assert flags[flags.index("--setting-sources") + 1] == ""
    allowed = [flags[i + 1] for i, f in enumerate(flags) if f == "--env-allowlist-only"]
    assert allowed == ["PATH", "HOME", "USER", "LANG", "TERM"]


def test_empty_allowlist_is_an_explicit_empty_value() -> None:
    flags = draft.launch_flags(
        make_launch(env_allowlist=[]), prompt_file="/p", input_files=[], proposal_id="x"
    )
    assert flags[flags.index("--env-allowlist-only") + 1] == ""


def test_resume_flags_drop_cwd_and_labels_only() -> None:
    launch = make_launch()
    start = draft.launch_flags(launch, prompt_file="/p", input_files=["/i"], proposal_id="x")
    resume = draft.launch_flags(
        launch, prompt_file="/p", input_files=["/i"], proposal_id="x", resume=True
    )
    removed = ["--cwd", "session-dir", "--label", "owner=self-improve", "--label", "proposal=x"]
    expected = list(start)
    for item in removed:
        expected.remove(item)
    assert resume == [*expected, "--reset", "model"]  # no model: a stale one is reset
    assert "--kind" in resume and "--reads-third-party" in resume


def test_resume_resets_the_model_only_when_there_is_none() -> None:
    flags = draft.launch_flags(
        make_launch(model="m1"), prompt_file="/p", input_files=[], proposal_id="x", resume=True
    )
    assert "--reset" not in flags and flags[flags.index("--model") + 1] == "m1"
    start = draft.launch_flags(make_launch(), prompt_file="/p", input_files=[], proposal_id="x")
    assert "--reset" not in start and "--model" not in start


def test_resume_resets_the_tools_only_when_there_are_none() -> None:
    flags = draft.launch_flags(
        make_launch(), prompt_file="/p", input_files=[], proposal_id="x", resume=True
    )
    assert "--tools" in flags and "tools" not in flags
    bare = make_launch()
    object.__setattr__(bare, "tools", ())
    flags = draft.launch_flags(bare, prompt_file="/p", input_files=[], proposal_id="x", resume=True)
    assert "--tools" not in flags
    assert [flags[i + 1] for i, f in enumerate(flags) if f == "--reset"] == ["model", "tools"]
    start = draft.launch_flags(bare, prompt_file="/p", input_files=[], proposal_id="x")
    assert "--reset" not in start


def test_subsecond_timeout_is_milliseconds() -> None:
    cfg = make_cfg(timeout="1.5s")
    pre = draft.skill_preflight(cfg, "self-improve:improve")
    launch = draft.launch_of(
        cfg, pre, draft.read_profile(draft.profile_path(cfg, pre), bundled=pre.bundled)
    )
    flags = draft.launch_flags(launch, prompt_file="/p", input_files=[], proposal_id="x")
    assert flags[flags.index("--timeout") + 1] == "1500ms"


# --- the plan check ---------------------------------------------------------------------------


def good_doc(launch: draft.Launch, **over: Any) -> dict[str, Any]:
    """The overrides over the fake's default plan that make it the plan this tool intends."""
    doc: dict[str, Any] = {
        "skill": launch.skill,
        "tools": list(launch.tools),
        "permission_profile": "file:" + launch.profile.sha256[:16],
        "sandbox": {"mode": launch.sandbox},
        "sandbox_lowered": launch.sandbox != "required",
        "profile": {"env": {"allow": list(launch.env_allowlist)}},
        "origins": {"tools": "flag", "sandbox": "flag", "model": "config", "timeout": "config"},
    }
    return _merge(doc, over)


def plan_document(over: dict[str, Any]) -> dict[str, Any]:
    """The fake's default start dry-run plan with ``over`` merged in (as the fake prints it)."""
    return _merge(fake_module().dry_run(new=True), over)


def fake_module() -> Any:
    path = Path(__file__).resolve().parent / "fakebin" / "claude-session"
    sys.path.insert(0, str(path.parent))
    try:
        loader = importlib.machinery.SourceFileLoader("fake_claude_session", str(path))
        spec = importlib.util.spec_from_loader("fake_claude_session", loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


@pytest.fixture
def gate_parts(fake_script: FakeScript) -> tuple[draft.Launch, statedir.StateDir]:
    return make_launch(), statedir.ensure_state_dir()


def run_gate(
    fake: FakeScript, parts: tuple[draft.Launch, statedir.StateDir], **over: Any
) -> draft.LaunchPlan:
    launch, state = parts
    fake.script("claude-session", "start_dry_run", {"doc": good_doc(launch, **over)})
    return draft.LaunchGate(launch, state).start_plan()


def mismatch(
    fake: FakeScript, parts: tuple[draft.Launch, statedir.StateDir], **over: Any
) -> pytest.ExceptionInfo[CliError]:
    with pytest.raises(CliError) as exc:
        run_gate(fake, parts, **over)
    return exc


def test_good_plan_passes_and_validates_against_the_pinned_schema(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, _ = gate_parts
    assert run_gate(fake_script, gate_parts).cwd == "/fake/state/sessions/cs-aaaaaaaa/work"
    assert schemacheck.errors(plan_document(good_doc(launch)), PLAN_SCHEMA) == []


def test_the_fakes_start_plan_is_what_a_real_start_prints() -> None:
    doc = plan_document({})
    assert doc["csession_id"] is None and doc["taints"] is True
    assert doc["profile"]["builtin"] is True and doc["cwd"].endswith("/sessions/cs-aaaaaaaa/work")
    assert len(doc["origins"]) >= 24
    for key in (
        "env.allow",
        "env_allowlist_only",
        "permission_profile_file",
        "interactive_timeout",
    ):
        assert key in doc["origins"]


@pytest.mark.parametrize("step", ["start_dry_run", "resume_dry_run", "exec_dry_run"])
@pytest.mark.parametrize("code", [0, 12, 20])
def test_every_document_the_fake_prints_validates_against_the_pinned_schema(
    step: str, code: int
) -> None:
    fake = fake_module()
    run = 2 if step == "resume_dry_run" else 1
    if code == 0:
        doc = fake.dry_run(run, new=step == "start_dry_run")
    else:
        doc = fake.failure_doc(step, [], run, code)
    assert schemacheck.errors(doc, PLAN_SCHEMA) == []
    assert (doc["would_fail"], doc["would_refuse"]) == {
        0: (None, None),
        12: ("claude_not_found", None),
        20: (None, "live"),
    }[code]


# One failing field each: every clause of ``ok`` refuses.
CLAUSES = {
    "tools": {"tools": ["Read"]},
    "tools_extra": {"tools": ["Read", "Write", "Bash", "Skill", "WebFetch"]},
    "tools_null": {"tools": None},
    "implicit_done": {"implicit_done": True},
    "mode": {"mode": "interactive"},
    "skill": {"skill": "other:improve"},
    "skill_null": {"skill": None},
    "profile_other_hash": {"permission_profile": "file:" + "f" * 16},
    "profile_name": {"permission_profile": "improve-draft"},
    "profile_null": {"permission_profile": None},
    "reads_third_party": {"profile": {"reads_third_party": False}},
    "setting_sources": {"profile": {"setting_sources": ["user"]}},
    "mcp": {"profile": {"mcp": "inherit"}},
    "env_inherit": {"profile": {"env": {"inherit": True}}},
    "env_allow_extra": {
        "profile": {"env": {"allow": ["PATH", "HOME", "USER", "LANG", "TERM", "X"]}}
    },
    "env_allow_missing": {"profile": {"env": {"allow": ["PATH"]}}},
    "env_set": {"profile": {"env": {"set_names": ["FOO"]}}},
    "env_path_prepend": {"profile": {"env": {"path_prepend": ["/x"]}}},
    "write_dirs": {"profile": {"write_dirs": ["/tmp"]}},
    "notes_context": {"profile": {"notes_context": True}},
    "claude_args": {"profile": {"claude_args": ["--dangerous"]}},
    "sandbox_mode": {"sandbox": {"mode": "off"}},
    "sandbox_lowered": {"sandbox_lowered": True},
    "repo": {"repo": "host/group/project"},
    "origin_config": {"origins": {"sandbox": "config"}},
    "origin_repo": {"origins": {"tools": "repo"}},
    "origin_derived": {"origins": {"cwd": "derived"}},
    "origin_previous_run_on_start": {"origins": {"cwd": "previous_run"}},
    "origin_repo_previous_run_on_start": {"origins": {"repo": "previous_run"}},
    "origin_unknown_key": {"origins": {"new_setting": "config"}},
}


@pytest.mark.parametrize("name", sorted(CLAUSES))
def test_each_clause_refuses_with_launch_settings_mismatch(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], name: str
) -> None:
    exc = mismatch(fake_script, gate_parts, **CLAUSES[name])
    assert reason(exc) == (12, "launch_settings_mismatch")
    assert "end_reason" not in exc.value.details


def test_open_origin_keys_may_come_from_config(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    run_gate(
        fake_script,
        gate_parts,
        origins={
            "model": "config",
            "timeout": "repo",
            "interactive_timeout": "config",
            "max_turns": "config",
        },
    )


def test_tools_are_compared_as_sets(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    run_gate(fake_script, gate_parts, tools=["Skill", "Bash", "Write", "Read"])


def test_sandbox_lowered_is_consistent_with_a_lowered_config(
    fake_script: FakeScript,
) -> None:
    launch = make_launch(sandbox="preferred")
    fake_script.script(
        "claude-session", "start_dry_run", {"doc": good_doc(launch, sandbox_lowered=True)}
    )
    assert draft.LaunchGate(launch, statedir.ensure_state_dir()).start_plan()
    fake_script.script(
        "claude-session", "start_dry_run", {"doc": good_doc(launch, sandbox_lowered=False)}
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, statedir.ensure_state_dir()).start_plan()
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_would_fail_gives_mismatch_with_end_reason(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script(
        "claude-session",
        "start_dry_run",
        {"exit": 12, "doc": good_doc(launch, would_fail="unsafe_setting_sources")},
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "launch_settings_mismatch")
    assert exc.value.details["end_reason"] == "unsafe_setting_sources"


def test_default_fake_would_fail_failure_document(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", {"exit": 12})
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert exc.value.details["end_reason"] == "claude_not_found"


def test_would_refuse_on_a_start_is_claude_session_error(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", {"exit": 20})  # would_refuse live
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "claude_session_error")


@pytest.mark.parametrize(
    "spec",
    [
        {"exit": 1},
        {"exit": 2},
        {"exit": 10},
        {"exit": 21},
        {"raw": ""},
        {"raw": "not json"},
        {"raw": "[]"},
        {"raw": "NaN"},
        {"raw": '{"dry_run": true}'},
        {"raw": '{"dry_run": false}'},
        {"raw": '{"a": 1, "a": 2}'},
    ],
)
def test_bad_output_or_exit_is_claude_session_error(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], spec: Any
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", spec)
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "claude_session_error")


@pytest.mark.parametrize(
    "over",
    [
        {"tools": "Read"},
        {"implicit_done": "no"},
        {"cwd": None},
        {"origins": {"tools": 5}},
        {"profile": {"env": {"allow": "PATH"}}},
        {"sandbox": {"mode": 3}},
    ],
)
def test_schema_mismatch_is_claude_session_error(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], over: Any
) -> None:
    exc = mismatch(fake_script, gate_parts, **over)
    assert reason(exc) == (12, "claude_session_error")


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"would_fail": "Bad Token!"}, 12),
        ({"would_fail": "a" * 65}, 12),
        ({"would_fail": "caf\u00e9"}, 12),
        ({"would_fail": "1abc"}, 12),
        ({"would_fail": ""}, 12),
        ({"would_refuse": "bogus"}, 20),
        ({"would_refuse": "LIVE"}, 20),
    ],
)
def test_a_bad_would_fail_or_would_refuse_token_is_claude_session_error(
    fake_script: FakeScript,
    gate_parts: tuple[draft.Launch, statedir.StateDir],
    over: dict[str, Any],
    code: int,
) -> None:
    """Each document carries the exit code its field needs, so the token check is what refuses
    it (not the exit/document consistency check)."""
    launch, state = gate_parts
    fake_script.script(
        "claude-session", "start_dry_run", {"exit": code, "doc": good_doc(launch, **over)}
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "claude_session_error")
    assert "end_reason" not in exc.value.details


def test_the_longest_valid_would_fail_token_is_kept(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    token = "a" + "b" * 63
    fake_script.script(
        "claude-session", "start_dry_run", {"exit": 12, "doc": good_doc(launch, would_fail=token)}
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "launch_settings_mismatch")
    assert exc.value.details["end_reason"] == token


def test_missing_field_is_claude_session_error(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    doc = draft_plan_without("sandbox_lowered", launch)
    fake_script.script("claude-session", "start_dry_run", {"raw": json.dumps(doc)})
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "claude_session_error")


def draft_plan_without(key: str, launch: draft.Launch) -> dict[str, Any]:
    doc = plan_document(good_doc(launch))
    del doc[key]
    return doc


def test_exit_and_document_that_disagree_are_refused(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    # exit 0 with would_fail set, and exit 12 without it
    fake_script.script(
        "claude-session", "start_dry_run", {"doc": good_doc(launch, would_fail="config_invalid")}
    )
    with pytest.raises(CliError) as first:
        draft.LaunchGate(launch, state).start_plan()
    plain = json.dumps(plan_document(good_doc(launch)))
    fake_script.script("claude-session", "start_dry_run", {"exit": 12, "raw": plain})
    with pytest.raises(CliError) as second:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(first) == reason(second) == (12, "claude_session_error")


def test_timeout_and_oversize_are_claude_session_error(
    fake_script: FakeScript,
    gate_parts: tuple[draft.Launch, statedir.StateDir],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch, state = gate_parts
    for flags in ({"timed_out": True}, {"truncated": True}):
        monkeypatch.setattr(
            gateway,
            "run",
            lambda argv, flags=flags, **kw: gateway.CallResult(
                tuple(argv), 0 if "truncated" in flags else -15, "{}", "", **flags
            ),
        )
        with pytest.raises(CliError) as exc:
            draft.LaunchGate(launch, state).start_plan()
        assert reason(exc) == (12, "claude_session_error")


def test_missing_binary_in_the_plan_check(
    gate_parts: tuple[draft.Launch, statedir.StateDir], monkeypatch: pytest.MonkeyPatch
) -> None:
    launch, state = gate_parts
    monkeypatch.setattr(
        gateway,
        "run",
        lambda argv, **kw: gateway.CallResult(tuple(argv), None, "", "", error="FileNotFoundError"),
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert reason(exc) == (12, "claude_session_missing")


def test_swapped_profile_file_changes_the_label_and_fails(
    fake_script: FakeScript, tmp_path: Path
) -> None:
    profile = profile_file(tmp_path / "p.yaml", "permissions:\n  deny: [A]\n")
    cfg = make_cfg(permission_profile=str(profile))
    pre = draft.skill_preflight(cfg, cfg.get("draft.skill"))
    launch = draft.launch_of(cfg, pre, draft.read_profile(str(profile)))
    other = draft.read_profile(str(_write(tmp_path / "q.yaml", "permissions:\n  deny: []\n")))
    fake_script.script(
        "claude-session",
        "start_dry_run",
        {"doc": good_doc(launch, permission_profile="file:" + other.sha256[:16])},
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, statedir.ensure_state_dir()).start_plan()
    assert reason(exc) == (12, "launch_settings_mismatch")


def _write(path: Path, text: str) -> Path:
    return profile_file(path, text)


def test_flags_carry_exactly_the_preflight_dirs(fake_script: FakeScript, plugins: Path) -> None:
    root = make_plugin(plugins, "acme", "rewrite")
    cfg = make_cfg(skill="acme:rewrite", skill_marker="m", plugin_dirs=[str(root)])
    pre = draft.skill_preflight(cfg, cfg.get("draft.skill"))
    launch = draft.launch_of(
        cfg, pre, draft.read_profile(draft.profile_path(cfg, pre), bundled=pre.bundled)
    )
    state = statedir.ensure_state_dir()
    fake_script.script("claude-session", "start_dry_run", {"doc": good_doc(launch)})
    draft.LaunchGate(launch, state).start_plan()
    argv = fake_script.calls("claude-session")[-1]["argv"]
    dirs = [argv[i + 1] for i, a in enumerate(argv) if a == "--plugin-dir"]
    assert dirs == [draft.bundled_plugin_dir(), str(root)]  # exactly what preflight settled
    assert dirs == list(pre.plugin_dirs)


def test_start_dry_run_runs_once_whatever_the_candidate_count(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", {"doc": good_doc(launch)})
    gate = draft.LaunchGate(launch, state)
    plans = [gate.start_plan() for _ in range(7)]
    assert plans == [plans[0]] * 7
    steps = [c["step"] for c in fake_script.calls("claude-session")]
    assert steps == ["start_dry_run"]


def test_a_failed_check_is_reused_too(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", {"exit": 12})
    gate = draft.LaunchGate(launch, state)
    for _ in range(3):
        with pytest.raises(CliError):
            gate.start_plan()
    assert len(fake_script.calls("claude-session")) == 1


def test_dry_run_argv_and_placeholders(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", {"doc": good_doc(launch)})
    draft.LaunchGate(launch, state).start_plan()
    argv = fake_script.calls("claude-session")[0]["argv"]
    assert argv[0] == "start" and argv[-2:] == ["--dry-run", "--json"]
    assert argv[argv.index("--cwd") + 1] == "session-dir"
    prompt = argv[argv.index("--prompt-file") + 1]
    assert prompt.startswith(str(state.root / "tmp") + "/plan-") and prompt.endswith("/prompt.md")
    inputs = [argv[i + 1] for i, a in enumerate(argv) if a == "--input-file"]
    assert [os.path.basename(p) for p in inputs] == ["request.json", "target.md"]
    assert not os.path.exists(os.path.dirname(prompt))  # removed afterwards
    assert list((state.root / "tmp").iterdir()) == []


def test_placeholders_are_removed_when_the_call_fails(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "start_dry_run", {"exit": 1})
    with pytest.raises(CliError):
        draft.LaunchGate(launch, state).start_plan()
    assert list((state.root / "tmp").iterdir()) == []


def test_no_untrusted_text_in_the_error(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script(
        "claude-session",
        "start_dry_run",
        {"exit": 1, "stderr": "SECRET-TEXT", "raw": "SECRET-TEXT"},
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).start_plan()
    assert "SECRET-TEXT" not in json.dumps(exc.value.envelope())
    assert "SECRET-TEXT" not in exc.value.text()


# --- resume mode ------------------------------------------------------------------------------


def resume_gate(
    fake: FakeScript, parts: tuple[draft.Launch, statedir.StateDir], **over: Any
) -> draft.LaunchPlan:
    launch, state = parts
    over.setdefault("cwd", "/fake/csession/work")
    fake.script("claude-session", "resume_dry_run", {"doc": good_doc(launch, **over)})
    return draft.LaunchGate(launch, state).resume_plan(SESSION, "/fake/csession", 2)


def test_resume_accepts_the_carried_cwd_and_repo_origins(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    plan = resume_gate(
        fake_script, gate_parts, origins={"cwd": "previous_run", "repo": "previous_run"}
    )
    assert plan.cwd == "/fake/csession/work"
    argv = fake_script.calls("claude-session")[0]["argv"]
    assert argv[:2] == ["resume", SESSION]
    assert "--cwd" not in argv and "--label" not in argv
    assert "--kind" in argv and "--reads-third-party" in argv


@pytest.mark.parametrize(
    "key", ["tools", "sandbox", "permission_profile", "skill", "env.inherit", "x"]
)
def test_resume_refuses_any_other_carried_origin(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], key: str
) -> None:
    with pytest.raises(CliError) as exc:
        resume_gate(fake_script, gate_parts, origins={key: "previous_run"})
    assert reason(exc) == (12, "launch_settings_mismatch")


@pytest.mark.parametrize("key", ["model", "timeout"])
def test_resume_accepts_a_model_or_timeout_carried_from_the_previous_run(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], key: str
) -> None:
    resume_gate(fake_script, gate_parts, origins={key: "previous_run"})  # open keys: not checked


def test_resume_refuses_tools_carried_from_the_previous_run(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    with pytest.raises(CliError) as exc:
        resume_gate(fake_script, gate_parts, origins={"tools": "previous_run"})
    assert reason(exc) == (12, "launch_settings_mismatch")


@pytest.mark.parametrize("value", ["config", "repo", "derived", "bogus"])
def test_resume_cwd_origin_must_be_fixed_or_carried(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], value: str
) -> None:
    with pytest.raises(CliError) as exc:
        resume_gate(fake_script, gate_parts, origins={"cwd": value})
    assert reason(exc) == (12, "launch_settings_mismatch")


@pytest.mark.parametrize("run", [1, 3, 99])
def test_resume_plan_for_another_run_number_is_a_mismatch(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], run: int
) -> None:
    with pytest.raises(CliError) as exc:
        resume_gate(fake_script, gate_parts, run=run)  # the plan says run N, we record run 2
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_resume_cwd_must_be_the_session_work_dir(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    with pytest.raises(CliError) as exc:
        resume_gate(fake_script, gate_parts, cwd="/elsewhere/work")
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_resume_cwd_is_compared_by_realpath(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], tmp_path: Path
) -> None:
    session = tmp_path / "sess"
    (session / "work").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(session)
    launch, state = gate_parts
    fake_script.script(
        "claude-session", "resume_dry_run", {"doc": good_doc(launch, cwd=str(alias / "work"))}
    )
    assert draft.LaunchGate(launch, state).resume_plan(SESSION, str(session), 2)
    # a work dir that is a symlink elsewhere does not match
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    fake_script.script(
        "claude-session", "resume_dry_run", {"doc": good_doc(launch, cwd=str(elsewhere))}
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).resume_plan(SESSION, str(session), 2)
    assert reason(exc) == (12, "launch_settings_mismatch")


def test_would_refuse_live_on_resume_is_already_running(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "resume_dry_run", {"exit": 20})
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).resume_plan(SESSION, "/fake/csession", 2)
    assert reason(exc) == (20, "already_running")


@pytest.mark.parametrize("refusal", ["tainted", "already_adopted", "expired"])
def test_other_refusals_on_resume_are_claude_session_error(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir], refusal: str
) -> None:
    launch, state = gate_parts
    fake_script.script(
        "claude-session",
        "resume_dry_run",
        {"exit": 20, "doc": good_doc(launch, would_refuse=refusal)},
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).resume_plan(SESSION, "/fake/csession", 2)
    assert reason(exc) == (12, "claude_session_error")


def test_resume_exit_10_is_session_gone(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script("claude-session", "resume_dry_run", {"exit": 10})
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).resume_plan(SESSION, "/fake/csession", 2)
    assert reason(exc) == (20, "session_gone")


def test_resume_would_fail_gives_mismatch_with_end_reason(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    launch, state = gate_parts
    fake_script.script(
        "claude-session",
        "resume_dry_run",
        {"exit": 12, "doc": good_doc(launch, would_fail="plugin_dir_missing")},
    )
    with pytest.raises(CliError) as exc:
        draft.LaunchGate(launch, state).resume_plan(SESSION, "/fake/csession", 2)
    assert exc.value.details["end_reason"] == "plugin_dir_missing"


def test_resume_is_not_cached_and_needs_a_valid_id(
    fake_script: FakeScript, gate_parts: tuple[draft.Launch, statedir.StateDir]
) -> None:
    resume_gate(fake_script, gate_parts)
    resume_gate(fake_script, gate_parts)
    assert [c["step"] for c in fake_script.calls("claude-session")] == ["resume_dry_run"] * 2
    launch, state = gate_parts
    with pytest.raises(ValueError):
        draft.LaunchGate(launch, state).resume_plan("--evil", "/x", 2)


def test_permission_label_ok() -> None:
    sha = "ab" * 32
    assert draft.permission_label_ok("file:" + sha[:12], sha)
    assert draft.permission_label_ok("file:" + sha, sha)
    assert not draft.permission_label_ok("file:" + sha[:11], sha)
    assert not draft.permission_label_ok("file:" + "c" * 16, sha)
    assert not draft.permission_label_ok("file:" + sha[:16] + "\n", sha)
    assert not draft.permission_label_ok("FILE:" + sha[:16], sha)
    assert not draft.permission_label_ok("x file:" + sha[:16], sha)  # contains, not starts with
    assert not draft.permission_label_ok("xfile:" + sha[:16], sha)
    assert not draft.permission_label_ok("file:" + sha[:16] + " file:" + sha[:16], sha)
    assert not draft.permission_label_ok("name", sha)
    assert not draft.permission_label_ok(None, sha)
