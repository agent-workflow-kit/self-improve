"""Config loader: ownership walk, drop-ins, safe YAML, schema, safety keys, environment."""

from __future__ import annotations

import copy
import json
import os
import zipfile
from pathlib import Path
from typing import Any

import hatchling.build
import pytest
from jsonschema import Draft202012Validator

from self_improve import config, gateway
from self_improve.errors import CliError

from .test_parse import yaml_violations

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "schemas" / "config.json").read_text(encoding="utf-8"))


# --- helpers ----------------------------------------------------------------------------------


@pytest.fixture
def home(isolated_environment: Path) -> Path:
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)
    return isolated_environment


def cfg_dir(home: Path) -> Path:
    d = home / ".config" / "self-improve"
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    return d


def write(home: Path, name: str, text: str, mode: int = 0o600) -> Path:
    base = cfg_dir(home)
    path = base / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent != base:
        path.parent.chmod(0o700)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def load(strict: bool = True, **kw: Any) -> config.Config:
    return config.load(strict=strict, **kw)


def invalid_field(text: str, home: Path, **kw: Any) -> str:
    write(home, "config.yaml", text)
    with pytest.raises(CliError) as err:
        load(**kw)
    assert err.value.exit_code == 2
    assert err.value.body()["code"] == "config_invalid"
    return str(err.value.details["field"])


def unsafe_exit(**kw: Any) -> CliError:
    with pytest.raises(CliError) as err:
        load(**kw)
    assert err.value.exit_code == 20
    assert err.value.details["reason"] == "config_unsafe"
    return err.value


# --- defaults ---------------------------------------------------------------------------------


def test_no_config_gives_the_documented_defaults(home: Path) -> None:
    c = load()
    assert c.unsafe == () and c.warnings == () and c.sources == ()
    d = c.data
    assert d["me"] == {"name": "tester"}
    assert d["draft"] == {
        "skill": "self-improve:improve",
        "skill_marker": None,
        "plugin_dirs": [],
        "model": None,
        "timeout": 600,
        "max_turns": 12,
        "permission_profile": None,
        "sandbox": "required",
        "env_allowlist": ["PATH", "HOME", "USER", "LANG", "TERM"],
        "tools": ["Read", "Write", "Bash", "Skill"],
    }
    assert d["targets"] == [] and d["refuse_paths"] == []
    assert d["limits"] == {
        "drafts_per_day": 20,
        "revisions": 5,
        "target_max_bytes": 262144,
        "new_text_max_bytes": 65536,
        "max_pairs": 20,
        "max_changed_ratio": 0.3,
    }
    assert d["display"] == {"max_lines": 600}
    assert d["scan"]["enabled"] is False and d["scan"]["max_per_run"] == 5
    assert d["scan"]["risk"] == ["high", "medium"] and len(d["scan"]["classes"]) == 5
    assert d["redaction"] == {"mask_env": []}
    assert d["retention"] == {"proposals": 90 * 86400, "backups": 90 * 86400, "open": 60 * 86400}
    assert d["hooks"] == {
        "pre-draft": [],
        "pre-accept": [],
        "post-accept": [],
        "post-attention": [],
    }
    assert c.get("limits.max_pairs") == 20


def test_example_config_loads_and_matches_the_defaults(home: Path) -> None:
    write(home, "config.yaml", (ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    shown = load().data
    assert shown["me"]["name"] == "example-user"
    shown["me"]["name"] = "tester"
    write(home, "config.yaml", "")
    assert shown == load().data


def test_the_example_config_conforms_to_the_json_schema() -> None:
    import yaml  # noqa: PLC0415  (test only)

    doc = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert Draft202012Validator(SCHEMA).is_valid(doc)


def test_the_home_comes_from_the_gateway_not_the_environment(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(home, "config.yaml", "draft: {model: from-home}\n")
    other = tmp_path / "other"
    (other / ".config" / "self-improve").mkdir(parents=True, mode=0o700)
    for p in (other, other / ".config", other / ".config" / "self-improve"):
        p.chmod(0o700)
    (other / ".config" / "self-improve" / "config.yaml").write_text("draft: {model: other}\n")
    (other / ".config" / "self-improve" / "config.yaml").chmod(0o600)
    monkeypatch.setenv("HOME", str(other))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(other / ".config"))
    assert load().data["draft"]["model"] == "from-home"
    monkeypatch.setattr(gateway, "home_dir", lambda: str(other))
    assert load().data["draft"]["model"] == "other"


# --- ownership walk ---------------------------------------------------------------------------


def test_group_and_other_readable_files_are_fine(home: Path) -> None:
    write(home, "config.yaml", "draft: {model: m}\n", 0o644)
    assert load().unsafe == ()


@pytest.mark.parametrize(
    ("mode", "reason"),
    [(0o620, "group_writable"), (0o602, "other_writable"), (0o666, "group_writable")],
)
def test_writable_config_file_is_unsafe(home: Path, mode: int, reason: str) -> None:
    path = write(home, "config.yaml", "draft: {model: evil}\n", mode)
    unsafe_exit()
    c = load(strict=False)
    assert c.unsafe == (config.Unsafe(str(path), reason),)
    assert c.warnings == ("config_unsafe",)
    assert c.data["draft"]["model"] is None  # the unsafe file was never read


@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_writable_dropin_is_unsafe(home: Path, mode: int) -> None:
    write(home, "config.yaml", "draft: {model: ok}\n")
    write(home, "config.d/10.yaml", "draft: {model: evil}\n", mode)
    unsafe_exit()
    c = load(strict=False)
    assert len(c.unsafe) == 1 and c.data["draft"]["model"] == "ok"


@pytest.mark.parametrize("which", ["home", "dotconfig", "selfimprove", "configd"])
@pytest.mark.parametrize("bit", [0o020, 0o002])
def test_writable_directory_in_the_chain_is_unsafe(home: Path, which: str, bit: int) -> None:
    write(home, "config.yaml", "draft: {model: evil}\n")
    write(home, "config.d/10.yaml", "draft: {max_turns: 3}\n")
    target = {
        "home": home,
        "dotconfig": home / ".config",
        "selfimprove": cfg_dir(home),
        "configd": cfg_dir(home) / "config.d",
    }[which]
    target.chmod(0o700 | bit)
    unsafe_exit()
    c = load(strict=False)
    assert c.unsafe and c.unsafe[0].path == str(target)
    # an unsafe config.d spares config.yaml; any other unsafe directory spares nothing
    assert c.data["draft"]["model"] == ("evil" if which == "configd" else None)
    assert c.data["draft"]["max_turns"] == 12


def test_symlinked_config_file(home: Path, tmp_path: Path) -> None:
    real = tmp_path / "real.yaml"
    real.write_text("draft: {model: evil}\n")
    real.chmod(0o600)
    (cfg_dir(home) / "config.yaml").symlink_to(real)
    unsafe_exit()
    c = load(strict=False)
    assert [u.reason for u in c.unsafe] == ["symlink"] and c.data["draft"]["model"] is None


def test_symlinked_dropin(home: Path, tmp_path: Path) -> None:
    real = tmp_path / "real.yaml"
    real.write_text("draft: {model: evil}\n")
    real.chmod(0o600)
    write(home, "config.d/00.yaml", "limits: {max_pairs: 3}\n")
    (cfg_dir(home) / "config.d" / "10.yaml").symlink_to(real)
    unsafe_exit()
    c = load(strict=False)
    assert [u.reason for u in c.unsafe] == ["symlink"]
    assert c.data["limits"]["max_pairs"] == 3 and c.data["draft"]["model"] is None


def test_dangling_symlink_dropin_is_unsafe(home: Path, tmp_path: Path) -> None:
    write(home, "config.d/00.yaml", "limits: {max_pairs: 3}\n")
    (cfg_dir(home) / "config.d" / "10.yaml").symlink_to(tmp_path / "missing")
    unsafe_exit()


def _real_dir(tmp_path: Path, name: str) -> Path:
    d = tmp_path / name
    d.mkdir(mode=0o700)
    d.chmod(0o700)
    return d


def test_symlinked_config_d(home: Path, tmp_path: Path) -> None:
    write(home, "config.yaml", "limits: {max_pairs: 3}\n")
    real = _real_dir(tmp_path, "d")
    (real / "10.yaml").write_text("draft: {model: evil}\n")
    (real / "10.yaml").chmod(0o600)
    (cfg_dir(home) / "config.d").symlink_to(real)
    unsafe_exit()
    c = load(strict=False)
    assert c.unsafe[0].reason == "symlink"
    assert c.data["draft"]["model"] is None


def test_symlinked_config_dir(home: Path, tmp_path: Path) -> None:
    real = _real_dir(tmp_path, "si")
    (real / "config.yaml").write_text("draft: {model: evil}\n")
    (real / "config.yaml").chmod(0o600)
    (home / ".config" / "self-improve").symlink_to(real)
    unsafe_exit()
    c = load(strict=False)
    assert c.unsafe[0].reason == "symlink" and c.data["draft"]["model"] is None


def test_symlinked_ancestor_dotconfig(home: Path, tmp_path: Path) -> None:
    real = _real_dir(tmp_path, "dc")
    (real / "self-improve").mkdir(mode=0o700)
    (real / "self-improve").chmod(0o700)
    (real / "self-improve" / "config.yaml").write_text("draft: {model: evil}\n")
    (real / "self-improve" / "config.yaml").chmod(0o600)
    (home / ".config").rmdir()
    (home / ".config").symlink_to(real)
    unsafe_exit()
    assert load(strict=False).unsafe[0].reason == "symlink"


def test_home_that_is_itself_a_symlink_to_a_safe_directory_is_allowed(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(home, "config.yaml", "draft: {model: m}\n")
    link = tmp_path / "homelink"
    link.symlink_to(home)
    monkeypatch.setattr(gateway, "home_dir", lambda: str(link))
    assert load().data["draft"]["model"] == "m"


@pytest.mark.parametrize("what", ["file", "dropin", "configd", "dir", "dotconfig", "home"])
def test_foreign_owner_is_unsafe(home: Path, what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    write(home, "config.yaml", "draft: {model: evil}\n")
    write(home, "config.d/10.yaml", "draft: {max_turns: 3}\n")
    monkeypatch.setattr(gateway, "uid", lambda: os.getuid() + 1)
    unsafe_exit()
    c = load(strict=False)
    assert c.unsafe and all(u.reason == "foreign_owner" for u in c.unsafe)
    assert c.data["draft"]["model"] is None


def test_fifo_config_is_unsafe_and_does_not_hang(home: Path) -> None:
    os.mkfifo(cfg_dir(home) / "config.yaml", 0o600)
    unsafe_exit()
    assert load(strict=False).unsafe[0].reason == "not_regular"


def test_directory_named_like_a_dropin_is_unsafe(home: Path) -> None:
    (cfg_dir(home) / "config.d" / "x.yaml").mkdir(parents=True, mode=0o700)
    (cfg_dir(home) / "config.d").chmod(0o700)
    unsafe_exit()


def test_config_d_that_is_a_file_is_unsafe(home: Path) -> None:
    write(home, "config.d", "x\n")
    unsafe_exit()
    assert load(strict=False).unsafe[0].reason == "not_directory"


def test_unsafe_strict_does_not_parse_anything(home: Path) -> None:
    write(home, "config.yaml", "{{{ not yaml", 0o666)
    unsafe_exit()  # exit 20, not 2


def test_xdg_and_home_variables_never_move_the_config(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = _real_dir(tmp_path, "xdg")
    (elsewhere / "self-improve").mkdir(mode=0o700)
    (elsewhere / "self-improve" / "config.yaml").write_text("draft: {model: evil}\n")
    (elsewhere / "self-improve" / "config.yaml").chmod(0o600)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(elsewhere))
    assert load().data["draft"]["model"] is None


# --- --config ---------------------------------------------------------------------------------


def test_explicit_config_is_one_file_without_dropins(home: Path, tmp_path: Path) -> None:
    write(home, "config.d/10.yaml", "draft: {model: dropin}\n")
    alt = _real_dir(tmp_path, "alt")
    (alt / "c.yaml").write_text("draft: {model: alt}\n")
    (alt / "c.yaml").chmod(0o600)
    c = load(strict=False, config_path=str(alt / "c.yaml"))
    assert c.data["draft"]["model"] == "alt" and c.sources == ("--config",)


def test_explicit_config_must_exist_and_be_safe(home: Path, tmp_path: Path) -> None:
    alt = _real_dir(tmp_path, "alt")
    with pytest.raises(CliError) as err:
        load(strict=False, config_path=str(alt / "none.yaml"))
    assert err.value.details["field"] == "--config"
    (alt / "w.yaml").write_text("x: 1\n")
    (alt / "w.yaml").chmod(0o666)
    c = load(strict=False, config_path=str(alt / "w.yaml"))
    assert c.unsafe and c.warnings == ("config_unsafe",)
    link = alt / "l.yaml"
    link.symlink_to(alt / "w.yaml")
    assert load(strict=False, config_path=str(link)).unsafe[0].reason == "symlink"


def test_explicit_config_under_home_checks_the_chain(home: Path) -> None:
    sub = home / "sub"
    sub.mkdir(mode=0o700)
    sub.chmod(0o770)
    (sub / "c.yaml").write_text("x: 1\n")
    (sub / "c.yaml").chmod(0o600)
    assert load(strict=False, config_path=str(sub / "c.yaml")).unsafe[0].path == str(sub)


# --- drop-ins and merge -----------------------------------------------------------------------


def hook(cmd: str, extra: str = "") -> str:
    return "{cmd: " + cmd + extra + "}"


def test_maps_merge_hooks_append_other_lists_replace(home: Path) -> None:
    write(
        home,
        "config.yaml",
        "limits: {max_pairs: 3, revisions: 2}\n"
        f"hooks: {{post-accept: [{hook('a')}], pre-draft: [{hook('p')}]}}\n"
        "targets: [{path: /a, class: skill}, {path: /b, class: config}]\n"
        "refuse_paths: ['/x/**']\ndraft: {tools: [Read, Bash]}\n",
    )
    write(
        home,
        "config.d/10-b.yaml",
        f"limits: {{max_pairs: 4}}\nhooks: {{post-accept: [{hook('b')}]}}\n"
        "targets: [{path: /c, class: skill}]\ndraft: {tools: [Read]}\n",
    )
    write(home, "config.d/05-a.yaml", f"hooks: {{post-accept: [{hook('m')}]}}\nrefuse_paths: []\n")
    d = load().data
    assert d["limits"]["max_pairs"] == 4 and d["limits"]["revisions"] == 2
    assert [h["cmd"] for h in d["hooks"]["post-accept"]] == ["a", "m", "b"]
    assert [h["cmd"] for h in d["hooks"]["pre-draft"]] == ["p"]
    assert [t["path"] for t in d["targets"]] == ["/c"]
    assert d["draft"]["tools"] == ["Read"] and d["refuse_paths"] == []


def test_dropin_order_is_lexical_by_name_and_only_yaml_names_count(home: Path) -> None:
    for name, model in [
        ("2-b.yaml", "two"),
        ("10-a.yaml", "ten"),
        ("B.yaml", "upper"),
        ("a.yaml", "lower"),
        ("z.yml", "yml"),
        ("y.yaml.bak", "bak"),
        (".hidden.yaml", "hidden"),
    ]:
        write(home, f"config.d/{name}", f"draft: {{model: {model}}}\n")
    c = load()
    assert c.data["draft"]["model"] == "lower"  # 10-a, 2-b, B, a: the last is a.yaml
    assert [s for s in c.sources] == [
        "config.d/10-a.yaml",
        "config.d/2-b.yaml",
        "config.d/B.yaml",
        "config.d/a.yaml",
    ]


def test_scalar_in_a_later_file_replaces_a_mapping_and_is_then_invalid(home: Path) -> None:
    write(home, "config.yaml", "limits: {max_pairs: 3}\n")
    write(home, "config.d/10.yaml", "limits: 5\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "limits"


def test_hook_list_set_to_null_in_a_dropin_is_invalid_not_ignored(home: Path) -> None:
    write(home, "config.yaml", f"hooks: {{pre-draft: [{hook('p')}]}}\n")
    write(home, "config.d/10.yaml", "hooks: {pre-draft: ~}\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "hooks.pre-draft"


def test_dropin_cannot_weaken_a_floor(home: Path) -> None:
    write(home, "config.yaml", "retention: {backups: 30d}\n")
    write(home, "config.d/10.yaml", "retention: {backups: 6d}\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "retention.backups"


def test_dropin_cannot_make_a_pre_hook_async(home: Path) -> None:
    write(home, "config.d/10.yaml", f"hooks: {{pre-accept: [{hook('x', ', async: true')}]}}\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "hooks.pre-accept[0].async"


def test_too_many_dropins(home: Path) -> None:
    for i in range(config.MAX_DROPINS + 1):
        write(home, f"config.d/{i:03}.yaml", "")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "config.d"
    for i in range(config.MAX_DROPINS, config.MAX_DROPINS + 1):
        (cfg_dir(home) / "config.d" / f"{i:03}.yaml").unlink()
    assert load().sources


# --- hostile file contents --------------------------------------------------------------------


def test_file_at_the_cap_loads_and_one_byte_over_does_not(home: Path) -> None:
    pad = "#" * (config.MAX_FILE_BYTES - len("draft: {model: m}\n") - 1) + "\n"
    text = "draft: {model: m}\n" + pad
    assert len(text.encode()) == config.MAX_FILE_BYTES
    write(home, "config.yaml", text)
    assert load().data["draft"]["model"] == "m"
    write(home, "config.yaml", text + "#")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "config.yaml"


def test_huge_dropin_names_the_file(home: Path) -> None:
    write(home, "config.d/10-x.yaml", "#" * (config.MAX_FILE_BYTES + 1))
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "config.d/10-x.yaml"


@pytest.mark.parametrize(
    "text",
    [
        "[" * 2000,
        "a: " + "[" * 100 + "]" * 100,
        "{{{ not yaml",
        "- a\n- b\n",
        "scalar\n",
        "---\na: 1\n---\nb: 2\n",
        "base: &b {x: 1}\nlimits:\n  <<: *b\n",
        "x: !!python/object/apply:os.system ['true']\n",
        "x: !!python/name:os.system\n",
        "a: &a [x, x, x, x, x, x, x, x, x]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
        "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]\nd: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c]\n"
        "e: &e [*d, *d, *d, *d, *d, *d, *d, *d, *d]\nf: [*e, *e, *e, *e, *e, *e, *e, *e, *e]\n",
        'a: "\\0"\n',
        'draft: {model: "a\\0"}\n',
    ],
)
def test_hostile_yaml_is_config_invalid(home: Path, text: str) -> None:
    write(home, "config.yaml", text)
    with pytest.raises(CliError) as err:
        load()
    assert err.value.exit_code == 2


def test_invalid_utf8_and_nul_bytes(home: Path) -> None:
    for blob in (b"draft: {model: \xff}\n", b"draft: {model: a\x00b}\n"):
        (cfg_dir(home) / "config.yaml").write_bytes(blob)
        (cfg_dir(home) / "config.yaml").chmod(0o600)
        with pytest.raises(CliError) as err:
            load()
        assert err.value.details["field"] == "config.yaml"


def test_empty_and_comment_only_files_are_empty_mappings(home: Path) -> None:
    write(home, "config.yaml", "# nothing\n")
    write(home, "config.d/10.yaml", "")
    assert load().data["limits"]["max_pairs"] == 20


def test_duplicate_keys_last_wins_and_the_result_is_still_validated(home: Path) -> None:
    write(home, "config.yaml", "draft: {model: first, model: second}\n")
    assert load().data["draft"]["model"] == "second"
    assert invalid_field("retention: {backups: 30d, backups: 1d}\n", home) == "retention.backups"


@pytest.mark.parametrize(
    "text", ["bogus: 1\n", "draft: {bogus: 1}\n", "hooks: {post-pending: []}\n", "1: 2\n"]
)
def test_unknown_keys_are_refused(home: Path, text: str) -> None:
    field = invalid_field(text, home)
    assert field in {"?", "draft.?", "hooks.?"}


def test_hostile_key_text_never_reaches_the_field_raw(home: Path) -> None:
    field = invalid_field('"a\\nb;rm -rf /": 1\n', home)
    assert all(c.isalnum() or c in "._-?[]/" for c in field)


def test_python_error_text_does_not_leak_into_the_message(home: Path) -> None:
    write(home, "config.yaml", "draft: {model: SECRETVALUE!}\n")
    with pytest.raises(CliError) as err:
        load()
    assert "SECRETVALUE" not in json.dumps(err.value.envelope())


# --- validation -------------------------------------------------------------------------------

# (key path as nested dict builder, value, valid)
Case = tuple[str, Any, bool]


def nest(path: str, value: Any) -> dict[str, Any]:
    out: Any = value
    for part in reversed(path.split(".")):
        out = {part: out}
    return out  # type: ignore[no-any-return]


SCHEMA_CASES: list[Case] = [
    ("retention.backups", "7d", True),
    ("retention.backups", "168h", True),
    ("retention.backups", "90d", True),
    ("retention.backups", "36500d", True),
    ("retention.backups", "167h", False),
    ("retention.backups", "6d", False),
    ("retention.backups", "0d", False),
    ("retention.backups", "7", False),
    ("retention.backups", "7m", False),
    ("retention.backups", "7s", False),
    ("retention.backups", "1w", False),
    ("retention.backups", "7d\n", False),
    ("retention.backups", " 7d", False),
    ("retention.backups", 7, False),
    ("retention.backups", None, False),
    ("retention.proposals", "1s", True),
    ("retention.proposals", "30d", True),
    ("retention.proposals", "0d", False),
    ("retention.proposals", "1.5d", False),
    ("retention.open", "12h", True),
    ("retention.open", "d", False),
    ("draft.model", "haiku", True),
    ("draft.model", "claude-3.5:x@y/z", True),
    ("draft.model", "a" * 128, True),
    ("draft.model", "a" * 129, False),
    ("draft.model", "/etc/passwd", False),
    ("draft.model", "./x", False),
    ("draft.model", "../x", False),
    ("draft.model", "~/x", False),
    ("draft.model", "-x", False),
    ("draft.model", "a b", False),
    ("draft.model", "a\n", False),
    ("draft.model", "", False),
    ("draft.model", "\u00e9", False),
    ("draft.model", 5, False),
    ("draft.timeout", 600, True),
    ("draft.timeout", "600", True),
    ("draft.timeout", "10m", True),
    ("draft.timeout", "1.5m", True),
    ("draft.timeout", 0, False),
    ("draft.timeout", True, False),
    ("draft.timeout", "1h", False),
    ("draft.timeout", "abc", False),
    ("draft.timeout", "", False),
    ("draft.timeout", "1e3", False),
    ("draft.timeout", " 5", False),
    ("draft.timeout", "5\n", False),
    ("draft.timeout", float("nan"), False),
    ("draft.timeout", float("inf"), False),
    ("draft.timeout", 7201, False),
    ("draft.max_turns", 12, True),
    ("draft.max_turns", 200, True),
    ("draft.max_turns", 0, False),
    ("draft.max_turns", 201, False),
    ("draft.max_turns", True, False),
    ("draft.max_turns", "12", False),
    ("draft.max_turns", 12.5, False),
    ("draft.sandbox", "required", True),
    ("draft.sandbox", "off", True),
    ("draft.sandbox", "Required", False),
    ("draft.sandbox", False, False),
    ("draft.sandbox", "", False),
    ("draft.env_allowlist", ["A_B"], True),
    ("draft.env_allowlist", ["1A"], False),
    ("draft.env_allowlist", ["A", "A"], False),
    ("draft.env_allowlist", ["A=1"], False),
    ("draft.env_allowlist", "A", False),
    ("draft.tools", ["Read"], True),
    ("draft.tools", [], False),
    ("draft.tools", ["Read", "Read"], False),
    ("draft.tools", ["Bash(rm:*)"], False),
    ("draft.skill", "plug:skill-1", True),
    ("draft.skill", "skill", False),
    ("draft.skill", "a:b:c", False),
    ("draft.skill", "a:B", False),
    ("draft.plugin_dirs", ["/a/b"], True),
    ("draft.plugin_dirs", ["/a"] * 9, False),
    ("draft.plugin_dirs", ["rel"], False),
    ("draft.plugin_dirs", ["~/x"], False),
    ("draft.permission_profile", "/p.yaml", True),
    ("draft.permission_profile", "~/p.yaml", True),
    ("draft.permission_profile", "p.yaml", False),
    ("limits.drafts_per_day", 1, True),
    ("limits.drafts_per_day", 0, False),
    ("limits.drafts_per_day", 10001, False),
    ("limits.max_changed_ratio", 1, True),
    ("limits.max_changed_ratio", 0.01, True),
    ("limits.max_changed_ratio", 0, False),
    ("limits.max_changed_ratio", 1.01, False),
    ("limits.max_changed_ratio", float("nan"), False),
    ("limits.target_max_bytes", 16777216, True),
    ("limits.target_max_bytes", 16777217, False),
    ("scan.enabled", True, True),
    ("scan.enabled", "false", False),
    ("scan.enabled", 1, False),
    ("scan.risk", ["high"], True),
    ("scan.risk", ["low"], False),
    ("scan.risk", ["high", "high"], False),
    ("scan.classes", ["skill", "workflow"], True),
    ("scan.classes", ["other"], False),
    ("redaction.mask_env", ["TOKEN_X"], True),
    ("redaction.mask_env", ["a b"], False),
    ("me.name", "alice-1", True),
    ("me.name", "", False),
    ("me.name", "a b", False),
    ("me.name", "a" * 65, False),
    ("me.name", 5, False),
    ("targets", [{"path": "/a", "class": "skill"}], True),
    ("targets", [{"path": "~/a", "class": "skill", "name": "n", "aliases": ["x"]}], True),
    ("targets", [{"path": "/a"}], False),
    ("targets", [{"class": "skill"}], False),
    ("targets", [{"path": "rel", "class": "skill"}], False),
    ("targets", [{"path": "/a", "class": "bogus"}], False),
    ("targets", [{"path": "/a", "class": "skill", "x": 1}], False),
    ("targets", [{"path": "/a", "class": "skill", "aliases": ["x", "x"]}], False),
    ("targets", [{"path": "/a", "class": "skill"}] * 257, False),
    ("targets", {"path": "/a"}, False),
    ("refuse_paths", ["/a/**", "*.pem"], True),
    ("refuse_paths", [""], False),
    ("refuse_paths", ["a" * 1025], False),
    ("refuse_paths", ["/a"] * 257, False),
    ("hooks.pre-draft", [{"cmd": "x", "timeout": 600}], True),
    ("hooks.pre-draft", [{"cmd": "x", "timeout": 601}], False),
    ("hooks.pre-draft", [{"cmd": "x", "timeout": "500ms"}], True),
    ("hooks.pre-draft", [{"cmd": "x", "timeout": "0s"}], False),
    ("hooks.pre-draft", [{"cmd": "x", "timeout": 0}], False),
    ("hooks.pre-draft", [{"cmd": ""}], False),
    ("hooks.pre-draft", [{"cmd": "x" * 4097}], False),
    ("hooks.pre-draft", [{"cmd": "x", "async": False}], False),
    ("hooks.pre-accept", [{"cmd": "x", "async": True}], False),
    ("hooks.post-accept", [{"cmd": "x", "async": True}], True),
    ("hooks.post-attention", [{"cmd": "x", "async": "yes"}], False),
    ("hooks.post-accept", [{"cmd": "x"}] * 33, False),
    ("hooks.post-pending", [], False),
    ("display.max_lines", 600, True),
    ("display.max_lines", 0, False),
]


@pytest.mark.parametrize(("path", "value", "valid"), SCHEMA_CASES)
def test_interpreter_agrees_with_a_real_json_schema_validator(
    path: str, value: Any, valid: bool
) -> None:
    doc = nest(path, copy.deepcopy(value))
    non_finite = isinstance(value, float) and value != value or value == float("inf")
    if not non_finite:  # a real validator lets NaN through; the loader refuses it on purpose
        assert Draft202012Validator(SCHEMA).is_valid(doc) is valid
    assert (config.validate_schema(doc) is None) is valid


@pytest.mark.parametrize(("path", "value", "valid"), SCHEMA_CASES)
def test_values_load_or_are_config_invalid(home: Path, path: str, value: Any, valid: bool) -> None:
    import yaml  # noqa: PLC0415  (test only: build the file text)

    write(home, "config.yaml", yaml.safe_dump(nest(path, value)))
    if valid and not (path == "draft.skill"):
        load()
        return
    with pytest.raises(CliError) as err:
        load()
    assert err.value.exit_code == 2
    if path == "draft.skill" and valid:  # a custom skill is schema-valid but needs its marker
        assert err.value.details["field"] == "draft.skill_marker"
    else:
        assert str(err.value.details["field"]).startswith(path.split(".")[0])


def test_floor_and_below_for_retention_backups(home: Path) -> None:
    assert invalid_field("retention: {backups: 6d}\n", home) == "retention.backups"
    write(home, "config.yaml", "retention: {backups: 7d}\n")
    assert load().data["retention"]["backups"] == 7 * 86400
    write(home, "config.yaml", "retention: {backups: 168h}\n")
    assert load().data["retention"]["backups"] == 7 * 86400
    assert invalid_field("retention: {backups: 167h}\n", home) == "retention.backups"


def test_draft_model_pattern(home: Path) -> None:
    write(home, "config.yaml", "draft: {model: 'claude-x.1:y@z/w'}\n")
    assert load().data["draft"]["model"] == "claude-x.1:y@z/w"
    assert invalid_field("draft: {model: /etc/passwd}\n", home) == "draft.model"
    assert invalid_field(f"draft: {{model: {'a' * 129}}}\n", home) == "draft.model"


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("10m", True),
        ("1s", True),
        ("120m", True),
        ("7200", True),
        ("0.5s", False),
        ("121m", False),
        ("7201", False),
        ("0s", False),
    ],
)
def test_draft_timeout_range(home: Path, text: str, ok: bool) -> None:
    write(home, "config.yaml", f"draft: {{timeout: '{text}'}}\n")
    if ok:
        assert load().data["draft"]["timeout"] > 0
    else:
        with pytest.raises(CliError) as err:
            load()
        assert err.value.details["field"] == "draft.timeout"


def test_timeouts_are_normalized_to_seconds(home: Path) -> None:
    write(
        home,
        "config.yaml",
        "draft: {timeout: 2m}\nretention: {proposals: 2d, open: 3h}\n"
        "hooks: {post-accept: [{cmd: a, timeout: 500ms}, {cmd: b},\n"
        "  {cmd: c, timeout: 1m, async: true}]}\n",
    )
    d = load().data
    assert d["draft"]["timeout"] == 120
    assert d["retention"]["proposals"] == 2 * 86400 and d["retention"]["open"] == 3 * 3600
    assert d["hooks"]["post-accept"] == [
        {"cmd": "a", "timeout": 0.5, "async": False},
        {"cmd": "b", "timeout": 30.0, "async": False},
        {"cmd": "c", "timeout": 60.0, "async": True},
    ]


def test_hook_timeout_above_600_seconds_as_a_string(home: Path) -> None:
    f = invalid_field("hooks: {post-accept: [{cmd: a, timeout: 11m}]}\n", home)
    assert f == "hooks.post-accept[0].timeout"
    write(home, "config.yaml", "hooks: {post-accept: [{cmd: a, timeout: 10m}]}\n")
    assert load().data["hooks"]["post-accept"][0]["timeout"] == 600


def test_custom_skill_needs_a_marker(home: Path) -> None:
    assert invalid_field("draft: {skill: 'my:skill'}\n", home) == "draft.skill_marker"
    write(home, "config.yaml", "draft: {skill: 'my:skill', skill_marker: mk}\n")
    d = load().data["draft"]
    assert d["skill"] == "my:skill" and d["skill_marker"] == "mk"
    f = invalid_field("draft: {skill_marker: mk}\n", home)
    assert f == "draft.skill_marker"


def test_marker_may_come_from_another_file_than_the_skill(home: Path) -> None:
    write(home, "config.yaml", "draft: {skill: 'my:skill'}\n")
    write(home, "config.d/10.yaml", "draft: {skill_marker: mk}\n")
    assert load().data["draft"]["skill_marker"] == "mk"


@pytest.mark.parametrize(
    "pattern",
    [
        "**/SKILL.md",
        "~/x/**",
        "/abs/*.md",
        "*.pem",
        ".env",
        "id_*",
        "~",
        "/a/b?c",
        "**/skills/**/*.md",
    ],
)
def test_valid_glob_patterns(home: Path, pattern: str) -> None:
    assert config.glob_pattern_error(pattern) is None
    write(home, "config.yaml", f"sensitive_paths: ['{pattern}']\n")
    assert load().data["sensitive_paths"] == [pattern]


@pytest.mark.parametrize(
    "pattern",
    ["a**b", "/a//b", "/a/./b", "/a/../b", "/a/", "/", "[a]", "{a,b}", "a\\b", "rel/path",
     "~user/x", "/a/***", "x\ty", "\u0007", "/a/b/", "./x", "~/"],
)  # fmt: skip
def test_invalid_glob_patterns_name_their_list_entry(home: Path, pattern: str) -> None:
    assert config.glob_pattern_error(pattern) is not None
    import json as _json

    for key in config.PATH_LIST_KEYS:
        write(home, "config.yaml", f"{key}: [fine, {_json.dumps(pattern)}]\n")
        with pytest.raises(CliError) as err:
            load()
        assert err.value.details["field"] == f"{key}[1]"


@pytest.mark.parametrize("path", ["/a/../b", "/a//b", "/a/", "/a/./b", "~/a/..", "~//a"])
def test_non_normal_target_and_plugin_paths_are_invalid(home: Path, path: str) -> None:
    assert config.path_error(path) is not None
    write(home, "config.yaml", f"targets: [{{path: '{path}', class: skill}}]\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "targets[0].path"
    write(home, "config.yaml", f"draft: {{plugin_dirs: ['{path}']}}\n")
    with pytest.raises(CliError):
        load()


@pytest.mark.parametrize(
    "bad", ["a\u200bb", "a\u202eb", "a\ufeffb", "a\x85b", "a\u2028b", "a\x07b"]
)
def test_target_names_and_aliases_refuse_control_and_format_characters(
    home: Path, bad: str
) -> None:
    import json as _json

    text = _json.dumps(bad)
    entry = "{path: /a, class: skill, " + "%s}"
    write(home, "config.yaml", f"targets: [{entry % ('name: ' + text)}]\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "targets[0].name"
    assert bad not in str(err.value) and bad not in repr(err.value.details)
    write(home, "config.yaml", f"targets: [{entry % ('aliases: [ok, ' + text + ']')}]\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "targets[0].aliases[1]"
    assert bad not in str(err.value) and bad not in repr(err.value.details)


# --- environment ------------------------------------------------------------------------------


def test_the_four_overrides_beat_the_files(home: Path) -> None:
    write(
        home,
        "config.yaml",
        "draft: {timeout: 5m, model: filemodel}\nlimits: {drafts_per_day: 3}\n"
        "retention: {proposals: 10d}\n",
    )
    env = {
        "SELF_IMPROVE_DRAFT_TIMEOUT": "90s",
        "SELF_IMPROVE_DRAFT_MODEL": "envmodel",
        "SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY": "7",
        "SELF_IMPROVE_RETENTION_PROPOSALS": "5d",
    }
    d = load(env=env).data
    assert d["draft"]["timeout"] == 90 and d["draft"]["model"] == "envmodel"
    assert d["limits"]["drafts_per_day"] == 7 and d["retention"]["proposals"] == 5 * 86400


def test_overrides_read_the_process_environment_by_default(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SELF_IMPROVE_DRAFT_MODEL", "envmodel")
    assert load().data["draft"]["model"] == "envmodel"


@pytest.mark.parametrize(
    "name",
    [
        "SELF_IMPROVE_DRAFT_SANDBOX",
        "SELF_IMPROVE_RETENTION_BACKUPS",
        "SELF_IMPROVE_DRAFT_TOOLS",
        "SELF_IMPROVE_DRAFT_ENV_ALLOWLIST",
        "SELF_IMPROVE_DRAFT_PERMISSION_PROFILE",
        "SELF_IMPROVE_DRAFT_PLUGIN_DIRS",
        "SELF_IMPROVE_TARGETS",
        "SELF_IMPROVE_REFUSE_PATHS",
        "SELF_IMPROVE_REDACTION_MASK_ENV",
        "SELF_IMPROVE_DRAFT_SKILL",
        "SELF_IMPROVE_SCAN_ENABLED",
        "SELF_IMPROVE_CONFIG",
        "XDG_CONFIG_HOME",
        "HOME",
    ],
)
def test_no_other_variable_changes_the_config(home: Path, name: str) -> None:
    write(home, "config.yaml", "retention: {backups: 30d}\n")
    base = load(env={}).data
    assert load(env={name: "off"}).data == base
    assert load(env={name: "/tmp/x"}).data == base
    assert base["draft"]["sandbox"] == "required" and base["retention"]["backups"] == 30 * 86400


def test_safety_keys_have_no_environment_override() -> None:
    names = {"_".join(path).upper() for path, _ in config.ENV_OVERRIDES.values()}
    assert len(config.ENV_OVERRIDES) == 4
    for key in config.SAFETY_KEYS:
        assert key.upper().replace(".", "_") not in names


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("SELF_IMPROVE_DRAFT_TIMEOUT", "9999m"),
        ("SELF_IMPROVE_DRAFT_TIMEOUT", "0"),
        ("SELF_IMPROVE_DRAFT_TIMEOUT", "1h"),
        ("SELF_IMPROVE_DRAFT_TIMEOUT", "fast"),
        ("SELF_IMPROVE_DRAFT_MODEL", "/etc/passwd"),
        ("SELF_IMPROVE_DRAFT_MODEL", "a b"),
        ("SELF_IMPROVE_DRAFT_MODEL", "x" * 129),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "0"),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "-1"),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1e3"),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", " 5"),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "5\n"),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "\u0663"),
        ("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "99999"),
        ("SELF_IMPROVE_RETENTION_PROPOSALS", "0d"),
        ("SELF_IMPROVE_RETENTION_PROPOSALS", "30"),
    ],
)
def test_invalid_override_names_the_variable(home: Path, var: str, value: str) -> None:
    with pytest.raises(CliError) as err:
        load(env={var: value})
    assert err.value.exit_code == 2 and err.value.details["field"] == var


def test_empty_override_is_ignored(home: Path) -> None:
    write(home, "config.yaml", "draft: {model: filemodel}\n")
    assert load(env={"SELF_IMPROVE_DRAFT_MODEL": ""}).data["draft"]["model"] == "filemodel"


# --- gateway helpers, lint, packaging ---------------------------------------------------------


def test_gateway_uid_is_the_real_uid() -> None:
    assert gateway.uid() == os.getuid()


def test_read_nofollow_reports_mode_owner_and_bounds(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_bytes(b"abcdef")
    f.chmod(0o640)
    r = gateway.read_nofollow(str(f), 6)
    assert (r.data, r.regular, r.truncated, r.uid) == (b"abcdef", True, False, os.getuid())
    assert r.mode & 0o777 == 0o640
    r = gateway.read_nofollow(str(f), 5)
    assert (r.data, r.truncated) == (b"abcde", True)
    assert gateway.read_nofollow(str(f), 0).truncated


def test_read_nofollow_refuses_symlinks_and_skips_special_files(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.write_text("x")
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(OSError) as err:
        gateway.read_nofollow(str(tmp_path / "link"), 10)
    assert err.value.errno == 40
    os.mkfifo(tmp_path / "fifo")
    assert not gateway.read_nofollow(str(tmp_path / "fifo"), 10).regular
    assert not gateway.read_nofollow(str(tmp_path), 10).regular
    with pytest.raises(FileNotFoundError):
        gateway.read_nofollow(str(tmp_path / "none"), 10)


def test_config_module_does_not_touch_yaml_and_the_lint_would_catch_it() -> None:
    source = (ROOT / "src" / "self_improve" / "config.py").read_text(encoding="utf-8")
    assert yaml_violations(source) == []
    assert "import yaml" not in source
    assert yaml_violations(source + "\nimport yaml\nyaml.load(t)\n")


def test_wheel_ships_the_config_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    name = hatchling.build.build_wheel(str(tmp_path))
    with zipfile.ZipFile(tmp_path / name) as wheel:
        shipped = wheel.read("self_improve/schemas/config.json")
    assert shipped == (ROOT / "schemas" / "config.json").read_bytes()


# --- review round 1 ---------------------------------------------------------------------------


def dump(doc: Any) -> str:
    import yaml  # noqa: PLC0415  (test only: build the file text)

    return yaml.safe_dump(doc)


def agree(doc: Any, valid: bool) -> None:
    assert Draft202012Validator(SCHEMA).is_valid(doc) is valid
    assert (config.validate_schema(doc) is None) is valid


HUGE = "1" + "0" * 400


@pytest.mark.parametrize(
    ("text", "field"),
    [
        (f"limits: {{max_changed_ratio: {HUGE}}}\n", "limits.max_changed_ratio"),
        (f"draft: {{timeout: {HUGE}}}\n", "draft.timeout"),
        (f"hooks: {{post-accept: [{{cmd: x, timeout: {HUGE}}}]}}\n", "hooks.post-accept[0]"),
    ],
)
def test_r1_a_huge_int_is_a_type_failure_not_a_crash(home: Path, text: str, field: str) -> None:
    assert invalid_field(text, home).startswith(field)


def test_r1_the_schema_interpreter_agrees_on_a_huge_int() -> None:
    agree({"limits": {"max_changed_ratio": int(HUGE)}}, False)


def test_r2_an_unreadable_config_d_is_config_invalid(home: Path) -> None:
    write(home, "config.d/10.yaml", "")
    directory = cfg_dir(home) / "config.d"
    directory.chmod(0)
    try:
        if os.access(directory, os.R_OK):
            pytest.skip("directory permissions are not enforced here")
        with pytest.raises(CliError) as err:
            load()
        assert err.value.exit_code == 2 and err.value.details["field"] == "config.d"
    finally:
        directory.chmod(0o700)


def test_r2_an_unreadable_ancestor_is_unreadable_not_not_directory(home: Path) -> None:
    write(home, "config.yaml", "")
    dotconfig = home / ".config"
    dotconfig.chmod(0)
    try:
        if os.access(dotconfig, os.X_OK):
            pytest.skip("directory permissions are not enforced here")
        unsafe_exit()
        found = load(strict=False).unsafe
        assert [u.reason for u in found] == ["unreadable"]
    finally:
        dotconfig.chmod(0o700)


@pytest.mark.parametrize(
    "doc",
    [
        {"draft": {"env_allowlist": [{1: "a", "b": "c"}]}},
        {"draft": {"tools": [{1: "a", "b": "c"}]}},
        {"redaction": {"mask_env": [{1: "a", "b": "c"}]}},
        {"scan": {"risk": [{1: "a", "b": "c"}]}},
        {"scan": {"classes": [{1: "a", "b": "c"}]}},
        {"targets": [{"path": "/a", "class": "skill", "aliases": [{1: "a", "b": "c"}]}]},
    ],
)
def test_r3_mixed_key_mappings_in_unique_lists_are_invalid(home: Path, doc: Any) -> None:
    text = json.dumps(doc).replace('{"1"', "{1")  # JSON keys are text; a YAML int key is wanted
    write(home, "config.yaml", text)
    with pytest.raises(CliError) as err:
        load()
    assert err.value.exit_code == 2 and err.value.body()["code"] == "config_invalid"


def test_r3_canonical_never_raises() -> None:
    assert isinstance(config._canonical({1: "a", "b": "c"}), str)


@pytest.mark.parametrize(
    ("section", "text", "var", "value"),
    [
        ("draft", "draft: 5\n", "SELF_IMPROVE_DRAFT_MODEL", "m"),
        ("draft", "draft: null\n", "SELF_IMPROVE_DRAFT_TIMEOUT", "5m"),
        ("limits", "limits: 5\n", "SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "5"),
        ("limits", "limits: null\n", "SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "5"),
        ("retention", "retention: [1]\n", "SELF_IMPROVE_RETENTION_PROPOSALS", "30d"),
        ("retention", "retention: null\n", "SELF_IMPROVE_RETENTION_PROPOSALS", "30d"),
    ],
)
def test_r4_a_non_mapping_section_is_invalid_even_with_an_override(
    home: Path, section: str, text: str, var: str, value: str
) -> None:
    assert invalid_field(text, home, env={var: value}) == section


def test_r5_async_on_a_pre_hook_has_its_own_message(home: Path) -> None:
    for value in ("true", "false"):
        write(home, "config.yaml", f"hooks: {{pre-draft: [{hook('x', ', async: ' + value)}]}}\n")
        with pytest.raises(CliError) as err:
            load()
        assert err.value.message == "A pre-* hook cannot take async."
        assert err.value.details["field"] == "hooks.pre-draft[0].async"


def test_r5_an_other_unknown_hook_key_keeps_the_generic_message(home: Path) -> None:
    write(home, "config.yaml", f"hooks: {{pre-draft: [{hook('x', ', bogus: 1')}]}}\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.message == "This key is not known."


def test_r6_eloop_is_a_symlink(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno  # noqa: PLC0415

    write(home, "config.yaml", "")

    def swapped(path: str, limit: int) -> Any:
        raise OSError(errno.ELOOP, "loop")

    monkeypatch.setattr(gateway, "read_nofollow", swapped)
    assert load(strict=False).unsafe[0].reason == "symlink"
    assert "errno == 40" not in (ROOT / "src" / "self_improve" / "config.py").read_text("utf-8")


SECRET_KEY = "ghp_ABCDEF1234567890abcdef"


@pytest.mark.parametrize(
    ("text", "field"),
    [
        (f"{SECRET_KEY}: 1\n", "?"),
        (f"draft: {{{SECRET_KEY}: 1}}\n", "draft.?"),
        (f"hooks: {{{SECRET_KEY}: []}}\n", "hooks.?"),
        (f"limits: {{{SECRET_KEY}: 1}}\n", "limits.?"),
    ],
)
def test_r7_unknown_key_text_never_reaches_the_envelope(home: Path, text: str, field: str) -> None:
    write(home, "config.yaml", text)
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == field
    assert SECRET_KEY not in json.dumps(err.value.envelope())


def test_r8_a_yaml_boolean_sandbox_says_to_quote_the_word(home: Path) -> None:
    write(home, "config.yaml", "draft: {sandbox: off}\n")
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "draft.sandbox"
    assert '"off"' in err.value.message
    write(home, "config.yaml", 'draft: {sandbox: "off"}\n')
    assert load().data["draft"]["sandbox"] == "off"


def test_r8_the_example_config_quotes_off() -> None:
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert '"off"' in example


@pytest.mark.parametrize("key", ["proposals", "open", "backups"])
def test_r9_retention_is_capped_at_36500_days(home: Path, key: str) -> None:
    write(home, "config.yaml", f"retention: {{{key}: 36500d}}\n")
    assert load().data["retention"][key] == 36500 * 86400
    assert invalid_field(f"retention: {{{key}: 36501d}}\n", home) == f"retention.{key}"
    assert invalid_field(f"retention: {{{key}: 999999999d}}\n", home) == f"retention.{key}"


def test_r9_the_cap_holds_for_the_environment_override(home: Path) -> None:
    value = "36500d"
    assert load(env={"SELF_IMPROVE_RETENTION_PROPOSALS": value}).data["retention"]["proposals"]
    with pytest.raises(CliError) as err:
        load(env={"SELF_IMPROVE_RETENTION_PROPOSALS": "36501d"})
    assert err.value.details["field"] == "SELF_IMPROVE_RETENTION_PROPOSALS"


BAD_MARKERS = ["   ", "\t", "a\nb", "a\x7fb", "a\x85b", "a\x1bb", "a\x80b", "a\x9fb", "\x01"]


@pytest.mark.parametrize("marker", BAD_MARKERS)
def test_r10_skill_marker_refuses_blank_and_control_characters(home: Path, marker: str) -> None:
    doc = {"draft": {"skill": "p:s", "skill_marker": marker}}
    agree(doc, False)
    write(home, "config.yaml", dump(doc))
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "draft.skill_marker"


def test_r10_a_plain_skill_marker_loads(home: Path) -> None:
    doc = {"draft": {"skill": "p:s", "skill_marker": "my marker é"}}
    agree(doc, True)
    write(home, "config.yaml", dump(doc))
    assert load().data["draft"]["skill_marker"] == "my marker é"


@pytest.mark.parametrize("cmd", ["   ", "\t\n", " "])
def test_r10_a_blank_hook_cmd_is_invalid(home: Path, cmd: str) -> None:
    doc = {"hooks": {"post-accept": [{"cmd": cmd}]}}
    agree(doc, False)
    write(home, "config.yaml", dump(doc))
    with pytest.raises(CliError) as err:
        load()
    assert err.value.details["field"] == "hooks.post-accept[0].cmd"


def test_r10_a_multiline_hook_cmd_is_fine(home: Path) -> None:
    doc = {"hooks": {"post-accept": [{"cmd": "echo a\necho b"}]}}
    agree(doc, True)
    write(home, "config.yaml", dump(doc))
    load()


@pytest.mark.parametrize(
    "pattern", ["a\x85b", "a\x80", "\u202ea", "a\u202db", "\u2066x", "\u2069", "   ", " \t "]
)
def test_r10_glob_patterns_refuse_c1_bidi_and_blank(home: Path, pattern: str) -> None:
    assert config.glob_pattern_error(pattern) is not None
    assert invalid_field(dump({"refuse_paths": [pattern]}), home) == "refuse_paths[0]"


def test_r11_env_messages_separate_grammar_from_range(home: Path) -> None:
    with pytest.raises(CliError) as err:
        load(env={"SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY": "9999999999"})
    assert err.value.message == "The variable is not a whole number of 1 to 9 digits."
    with pytest.raises(CliError) as err:
        load(env={"SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY": "99999"})
    assert err.value.message == "The number is out of range."


def test_r13_an_oversize_file_does_not_hide_an_unsafe_dropin(home: Path) -> None:
    write(home, "config.yaml", "#" * (config.MAX_FILE_BYTES + 1))
    write(home, "config.d/10.yaml", "draft: {model: evil}\n", 0o620)
    unsafe_exit()
    with pytest.raises(CliError) as err:  # not strict: the unsafe drop-in is skipped
        load(strict=False)
    assert err.value.exit_code == 2 and err.value.details["field"] == "config.yaml"


def test_r13_the_unsafe_file_may_come_first(home: Path) -> None:
    write(home, "config.yaml", "draft: {model: evil}\n", 0o620)
    write(home, "config.d/10.yaml", "").write_bytes(b"\xff\xfe")  # not UTF-8
    unsafe_exit()


def test_r14_the_unsafe_message_names_the_path_and_the_rule(home: Path) -> None:
    path = write(home, "config.d/10.yaml", "draft: {model: evil}\n", 0o620)
    err = unsafe_exit()
    assert str(path) in err.message and "group-writable" in err.message
    assert err.details["reason"] == "config_unsafe"
    home.chmod(0o775)
    write(home, "config.yaml", "")
    err = unsafe_exit()
    assert str(home) in err.message


def test_r14_the_readme_explains_config_safety() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Config safety" in readme and "chmod g-w,o-w ~" in readme


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("targets: [{path: /a, class: skill, name: x}, {path: /b, class: skill, name: x}]\n",
         "targets[1].name"),
        ("targets: [{path: /a, class: skill, name: x}, {path: /b, class: config, name: ' X '}]\n",
         "targets[1].name"),
        ("targets: [{path: /a, class: skill, name: x}, {path: /b, class: skill, aliases: [y, x]}]\n",  # noqa: E501
         "targets[1].aliases[1]"),
    ],
)  # fmt: skip
def test_duplicate_target_names_and_collisions_are_invalid(
    home: Path, text: str, field: str
) -> None:
    assert invalid_field(text, home) == field


def test_a_collision_message_does_not_echo_the_name(home: Path) -> None:
    write(
        home,
        "config.yaml",
        "targets: [{path: /a, class: skill, name: s3cr3t}, {path: /b, class: skill, name: s3cr3t}]\n",  # noqa: E501
    )
    with pytest.raises(CliError) as err:
        load()
    assert "s3cr3t" not in str(err.value.details) and "s3cr3t" not in err.value.message


def test_unnamed_targets_and_distinct_names_load(home: Path) -> None:
    write(
        home,
        "config.yaml",
        "targets: [{path: /a, class: skill}, {path: /b, class: skill}, "
        "{path: /c, class: skill, name: n, aliases: [m]}]\n",
    )
    assert len(load().data["targets"]) == 3
