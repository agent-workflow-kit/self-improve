"""The safe open walk, the target checks, the identity roots and the plugin-cache rule (#10).

Everything runs in temporary directories; the autouse fixture points the gateway home at a
private tree. Races are made deterministic by wrapping a gateway function, never by timing.
"""

from __future__ import annotations

import os
import signal
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, targets
from self_improve.errors import CliError

from . import schemacheck

MAX = 262_144
needs_user = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    base = tmp_path / "work"
    base.mkdir()
    return base


@pytest.fixture
def home(isolated_environment: Path) -> Path:
    return isolated_environment


def make(path: Path, text: str | bytes = "hello\n", mode: int = 0o644) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    path.chmod(mode)
    return str(path)


def refusal(path: str, **kw: Any) -> CliError:
    kw.setdefault("max_bytes", MAX)
    kw.setdefault("roots", ())
    with pytest.raises(CliError) as caught:
        targets.safe_open(path, **kw)
    return caught.value


def rule(path: str, **kw: Any) -> str:
    error = refusal(path, **kw)
    assert error.details["reason"] == "refused_target", error.details
    return str(error.details["rule"])


def roots_for(home: Path, **kw: Any) -> tuple[targets.IdentityRoot, ...]:
    kw.setdefault("runtime_refused", [])
    kw.setdefault("xdg_state_home", None)
    return targets.identity_roots(home=str(home), **kw)


@pytest.fixture
def deadline() -> Iterator[None]:
    """Fail instead of hanging if an open blocks (a FIFO must never be opened)."""

    def boom(*_: object) -> None:
        raise AssertionError("the open blocked")

    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


# --- the happy path ----------------------------------------------------------------------------


def test_an_ordinary_file_is_read_once_with_its_identity(work: Path) -> None:
    path = make(work / "a" / "CLAUDE.md", "one\ntwo\n")
    opened = targets.safe_open(path, max_bytes=MAX, roots=())
    info = os.stat(path)
    assert opened.data == b"one\ntwo\n"
    assert opened.target is not None
    assert opened.target.text == "one\ntwo\n" and opened.target.ending == "\n"
    ident = opened.identity
    assert (ident.dev, ident.ino, ident.mode, ident.uid) == (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
    )
    assert ident.size == 8
    assert len(ident.sha256) == 64
    assert not opened.executable and opened.identity_tier is None


def test_the_hash_is_of_the_bytes_read(work: Path) -> None:
    import hashlib

    path = make(work / "x.md", "abc\n")
    assert (
        targets.safe_open(path, max_bytes=MAX, roots=()).identity.sha256
        == hashlib.sha256(b"abc\n").hexdigest()
    )


def test_a_crlf_only_file_passes(work: Path) -> None:
    opened = targets.safe_open(make(work / "x.md", b"a\r\nb\r\n"), max_bytes=MAX, roots=())
    assert opened.target is not None
    assert opened.target.ending == "\r\n"


def test_an_empty_file_passes(work: Path) -> None:
    assert targets.safe_open(make(work / "e.md", b""), max_bytes=MAX, roots=()).data == b""


def test_a_deep_path_opens(work: Path) -> None:
    deep = work
    for i in range(150):
        deep = deep / f"d{i}"
    assert targets.safe_open(make(deep / "f.md"), max_bytes=MAX, roots=()).data == b"hello\n"


def test_the_execute_bit_is_reported_from_the_descriptor(work: Path) -> None:
    opened = targets.safe_open(make(work / "run.sh", "x\n", 0o755), max_bytes=MAX, roots=())
    assert opened.executable


def test_an_unnormalized_path_is_a_path_error_not_an_open(work: Path) -> None:
    for bad in ("rel/x", "/a/../b", "/a//b", "/a/", "~/x", "/"):
        with pytest.raises(targets.PathError):
            targets.safe_open(bad, max_bytes=MAX, roots=())


# --- walk refusals -----------------------------------------------------------------------------


def test_a_missing_file_and_a_missing_ancestor(work: Path) -> None:
    assert rule(str(work / "nope.md")) == "missing"
    assert rule(str(work / "no" / "dir" / "x.md")) == "missing"


def test_a_symlink_leaf_is_refused(work: Path) -> None:
    real = make(work / "real.md")
    (work / "link.md").symlink_to(real)
    assert rule(str(work / "link.md")) == "symlink"


def test_a_symlink_in_an_ancestor_is_refused(work: Path) -> None:
    make(work / "real" / "x.md")
    (work / "alias").symlink_to(work / "real")
    assert rule(str(work / "alias" / "x.md")) == "symlink"


def test_a_symlink_to_a_directory_leaf_and_a_dangling_link(work: Path) -> None:
    (work / "d").mkdir()
    (work / "l").symlink_to(work / "d")
    (work / "dangling").symlink_to(work / "gone")
    assert rule(str(work / "l")) == "symlink"
    assert rule(str(work / "dangling")) == "symlink"


def test_a_looping_symlink_is_refused(work: Path) -> None:
    (work / "a").symlink_to(work / "b")
    (work / "b").symlink_to(work / "a")
    assert rule(str(work / "a")) == "symlink"
    assert rule(str(work / "a" / "x.md")) == "symlink"


def test_a_file_used_as_an_ancestor(work: Path) -> None:
    make(work / "f")
    assert rule(str(work / "f" / "x.md")) == "not_directory"


def test_a_directory_leaf_is_not_regular(work: Path) -> None:
    (work / "d").mkdir()
    assert rule(str(work / "d")) == "not_regular"


@pytest.mark.usefixtures("deadline")
def test_a_fifo_leaf_is_refused_without_blocking(work: Path) -> None:
    os.mkfifo(work / "pipe")
    assert rule(str(work / "pipe")) == "not_regular"


def test_a_socket_leaf_is_refused(work: Path) -> None:
    import socket

    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.bind(str(work / "s"))
        assert rule(str(work / "s")) == "not_regular"
    finally:
        sock.close()


def test_a_device_leaf_is_refused(work: Path) -> None:
    assert rule("/dev/null") == "not_regular"


def test_a_non_regular_leaf_is_never_opened(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.mkfifo(work / "pipe")
    calls: list[str] = []
    monkeypatch.setattr(gateway, "open_file_at", lambda fd, name: calls.append(name) or 0)
    assert rule(str(work / "pipe")) == "not_regular"
    assert calls == []


def test_a_world_writable_ancestor_without_sticky_is_refused(work: Path) -> None:
    path = make(work / "w" / "x.md")
    (work / "w").chmod(0o777)
    assert rule(path) == "unsafe_ancestor"
    (work / "w").chmod(0o1777)  # the /tmp shape is fine
    assert targets.safe_open(path, max_bytes=MAX, roots=()).data == b"hello\n"


def test_a_group_writable_ancestor_is_allowed(work: Path) -> None:
    path = make(work / "g" / "x.md")
    (work / "g").chmod(0o775)
    assert targets.safe_open(path, max_bytes=MAX, roots=())


# --- leaf checks -------------------------------------------------------------------------------


def test_a_hard_linked_file_is_refused(work: Path) -> None:
    path = make(work / "a.md")
    os.link(path, work / "b.md")
    assert rule(path) == "multiple_links"


def test_a_foreign_owner_is_refused(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = make(work / "a.md")
    monkeypatch.setattr(gateway, "current_uid", lambda: os.geteuid() + 1)
    assert rule(path) == "not_owner"


@needs_user
def test_a_read_only_file_is_refused(work: Path) -> None:
    assert rule(make(work / "a.md", mode=0o444)) == "target_readonly"


@pytest.mark.parametrize("bits", [stat.S_ISUID, stat.S_ISGID, stat.S_ISVTX])
def test_setuid_setgid_and_sticky_are_refused(work: Path, bits: int) -> None:
    path = make(work / "a.md", mode=0o644 | bits)
    if not os.stat(path).st_mode & bits:
        pytest.skip("this file system drops the bit")
    assert rule(path) == "special_bits"


def test_a_world_writable_file_is_refused(work: Path) -> None:
    assert rule(make(work / "a.md", mode=0o666)) == "target_world_writable"


def test_an_oversize_file_is_refused_by_fstat_before_any_read(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "big.md", "x" * 101)
    reads: list[int] = []
    real = gateway.read_fd
    monkeypatch.setattr(gateway, "read_fd", lambda fd, n: reads.append(n) or real(fd, n))
    assert rule(path, max_bytes=100) == "target_too_large"
    assert reads == []


def test_a_file_that_grew_past_the_cap_is_refused_by_the_bounded_read(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "g.md", "x" * 50)
    real = gateway.fstat_fd

    def lying(fd: int) -> os.stat_result:
        info = real(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == 50:
            values = list(info)
            values[stat.ST_SIZE] = 10  # fstat said small, the read is large
            return os.stat_result(values)
        return info

    monkeypatch.setattr(gateway, "fstat_fd", lying)
    assert rule(path, max_bytes=20) == "target_too_large"


def test_the_exact_cap_passes_and_one_over_fails(work: Path) -> None:
    assert targets.safe_open(make(work / "a.md", "x" * 100), max_bytes=100, roots=())
    assert rule(make(work / "b.md", "x" * 101), max_bytes=100) == "target_too_large"


def test_the_read_is_bounded_to_the_cap_plus_one(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "a.md", "x" * 10)
    seen: list[int] = []
    real = gateway.read_fd
    monkeypatch.setattr(gateway, "read_fd", lambda fd, n: seen.append(n) or real(fd, n))
    targets.safe_open(path, max_bytes=64, roots=())
    assert seen == [64]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"\xff\xfe bad\n", "not_utf8"),
        (b"a\x00b\n", "nul_byte"),
        (b"a\nb\r\nc\n", "mixed_line_endings"),
        (b"a\rb\n", "bare_cr"),
        (b"a\r\nb\rc\r\n", "bare_cr"),
    ],
)
def test_content_checks(work: Path, content: bytes, expected: str) -> None:
    assert rule(make(work / "a.md", content)) == expected


@needs_user
def test_an_unwritable_parent_directory_is_refused(work: Path) -> None:
    path = make(work / "ro" / "a.md")
    (work / "ro").chmod(0o555)
    try:
        assert rule(path) == "parent_not_writable"
    finally:
        (work / "ro").chmod(0o755)


def test_unicode_and_odd_names_open(work: Path) -> None:
    for name in ("café.md", "a b.md", "-x.md", "日本.md", "a'b.md", "a;b$(x).md"):
        assert targets.safe_open(make(work / name), max_bytes=MAX, roots=()).data == b"hello\n"


# --- races -------------------------------------------------------------------------------------


def test_a_directory_swapped_for_a_link_during_the_walk_is_refused(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "a" / "b" / "x.md")
    other = work / "elsewhere"
    make(other / "x.md", "evil\n")
    real = gateway.open_dir_at

    def swapping(fd: int, name: str) -> int:
        out = real(fd, name)
        if name == "a":  # after ``a`` is open, replace ``b`` with a link before it is opened
            (work / "a" / "b" / "x.md").unlink()
            (work / "a" / "b").rmdir()
            (work / "a" / "b").symlink_to(other)
        return out

    monkeypatch.setattr(gateway, "open_dir_at", swapping)
    assert rule(path) == "symlink"


def test_a_leaf_swapped_for_a_link_after_the_check_is_refused(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "x.md")
    target = make(work / "secret.md", "evil\n")
    real = gateway.open_file_at

    def swapping(fd: int, name: str) -> int:
        (work / "x.md").unlink()
        (work / "x.md").symlink_to(target)
        return real(fd, name)

    monkeypatch.setattr(gateway, "open_file_at", swapping)
    assert rule(path) == "symlink"


def test_a_leaf_replaced_by_another_file_after_the_check_is_refused(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "x.md")
    real = gateway.open_file_at

    os.link(path, work / "keep")  # keeps the old inode alive so the new file gets another one

    def swapping(fd: int, name: str) -> int:
        (work / "x.md").unlink()
        make(work / "x.md", "other\n")
        return real(fd, name)

    monkeypatch.setattr(gateway, "open_file_at", swapping)
    assert rule(path) == "changed_during_open"


def test_the_descriptor_walk_never_resolves_the_whole_path_by_name(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every open goes through a directory descriptor; ``os.open`` of the path is never used."""
    path = make(work / "a" / "x.md")
    real = os.open
    full: list[str] = []

    def spy(p: Any, flags: int, *args: Any, **kw: Any) -> int:
        if kw.get("dir_fd") is None:
            full.append(str(p))
        return real(p, flags, *args, **kw)

    monkeypatch.setattr(os, "open", spy)
    targets.safe_open(path, max_bytes=MAX, roots=())
    assert full == ["/"]


# --- identity compare --------------------------------------------------------------------------


def test_a_directory_reached_by_another_name_is_caught_by_identity(work: Path, home: Path) -> None:
    """An alias of a root (a bind mount, a case-folding name) shares its (st_dev, st_ino)."""
    ssh = home / ".ssh"
    path = make(ssh / "config")
    roots = roots_for(home)
    assert rule(path, roots=roots) == "ssh_dir"
    # The same directory under a name no pattern matches: simulate the alias with a root built
    # from the real directory's identity but a path the string tier cannot see.
    info = os.stat(work)
    alias_roots = (targets.IdentityRoot(info.st_dev, info.st_ino, "refused", "ssh_dir"),)
    assert rule(make(work / "inside.md"), roots=alias_roots) == "ssh_dir"


def test_a_sensitive_root_gives_a_sensitive_identity_tier(work: Path, home: Path) -> None:
    info = os.stat(work)
    roots = (targets.IdentityRoot(info.st_dev, info.st_ino, "sensitive", "config_home"),)
    opened = targets.safe_open(make(work / "x.md"), max_bytes=MAX, roots=roots)
    assert opened.identity_tier == targets.TierDecision("sensitive", "config_home")
    ordinary = targets.TierDecision("ordinary", "ordinary_default")
    assert targets.escalate(ordinary, opened.identity_tier).tier == "sensitive"
    refused = targets.TierDecision("refused", "ssh_dir")
    assert targets.escalate(refused, opened.identity_tier) == refused


def test_refused_beats_sensitive_when_both_roots_are_ancestors(work: Path) -> None:
    outer, inner = os.stat(work), os.stat(work / "in") if (work / "in").mkdir() is None else None
    assert inner is not None
    roots = (
        targets.IdentityRoot(inner.st_dev, inner.st_ino, "refused", "config_dir"),
        targets.IdentityRoot(outer.st_dev, outer.st_ino, "sensitive", "config_home"),
    )
    assert rule(make(work / "in" / "x.md"), roots=roots) == "config_dir"


def test_a_hard_link_to_a_named_credentials_file_is_caught_by_identity(
    work: Path, home: Path
) -> None:
    netrc = make(home / ".netrc", "machine x\n", 0o600)
    os.link(netrc, work / "innocent.md")
    roots = roots_for(home)
    # The identity rule is reported, not the link count: the match comes first.
    assert rule(str(work / "innocent.md"), roots=roots) == "netrc"


def test_the_leaf_named_by_a_sensitive_file_root(work: Path) -> None:
    path = make(work / "x.md")
    info = os.stat(path)
    roots = (targets.IdentityRoot(info.st_dev, info.st_ino, "sensitive", "config_sensitive"),)
    assert targets.safe_open(path, max_bytes=MAX, roots=roots).identity_tier is not None


def test_identity_roots_cover_runtime_roots_xdg_and_config_patterns(work: Path, home: Path) -> None:
    pkg = work / "pkg"
    pkg.mkdir()
    xdg = work / "xdg"
    (xdg / "claude-session").mkdir(parents=True)
    extra = work / "extra"
    extra.mkdir()
    (home / ".ssh").mkdir()
    (home / ".local/state/self-improve").mkdir(parents=True)
    (home / "mine").mkdir()
    rules = {
        r.rule
        for r in roots_for(
            home,
            runtime_refused=[str(pkg)],
            xdg_state_home=str(xdg),
            refuse=["~/mine/**", str(extra) + "/**", "/never/**", "*.pem", "~/x*/**"],
        )
    }
    assert {"runtime_root", "xdg_claude_session", "ssh_dir", "state_dir", "config_refused"} <= rules


def test_a_missing_root_is_skipped_and_the_lists_are_stat_once(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = gateway.stat_follow
    monkeypatch.setattr(gateway, "stat_follow", lambda p: calls.append(p) or real(p))
    roots = roots_for(home)
    assert len(calls) == len(set(calls))
    assert all(r.rule != "ssh_dir" for r in roots)  # ~/.ssh does not exist in the test home
    assert "/" + "never" not in calls


def test_an_aliased_root_through_a_symlink_is_stat_followed(work: Path, home: Path) -> None:
    real = work / "dotfiles-ssh"
    make(real / "id", "k\n")
    (home / ".ssh").symlink_to(real)
    roots = roots_for(home)
    assert rule(str(real / "id"), roots=roots) == "ssh_dir"


def test_a_bad_runtime_root_raises_for_the_roots(home: Path) -> None:
    with pytest.raises(ValueError):
        roots_for(home, runtime_refused=["rel"])


# --- reopen ------------------------------------------------------------------------------------


def test_reopen_accepts_the_same_file_and_bytes(work: Path) -> None:
    path = make(work / "a.md")
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    assert targets.reopen(path, first.identity, max_bytes=MAX, roots=()).identity == first.identity


@pytest.mark.parametrize(
    "change",
    [
        lambda p: Path(p).write_text("changed\n"),
        lambda p: os.chmod(p, 0o600),
        lambda p: (
            os.link(p, p + ".keep"),
            os.unlink(p),
            Path(p).write_text("hello\n"),
            os.chmod(p, 0o644),
        ),
    ],
    ids=["content", "mode", "replaced"],
)
def test_reopen_after_a_change_is_stale(work: Path, change: Callable[[str], object]) -> None:
    path = make(work / "a.md")
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    change(path)
    with pytest.raises(CliError) as caught:
        targets.reopen(path, first.identity, max_bytes=MAX, roots=())
    assert caught.value.details["reason"] == "stale"


def test_reopen_refuses_a_link_swapped_in_after_the_first_open(work: Path) -> None:
    path = make(work / "a.md")
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    other = make(work / "b.md")
    os.unlink(path)
    os.symlink(other, path)
    with pytest.raises(CliError) as caught:
        targets.reopen(path, first.identity, max_bytes=MAX, roots=())
    assert caught.value.details["rule"] == "symlink"


# --- plugin cache ------------------------------------------------------------------------------


def cache_error(path: str) -> CliError:
    error = targets.plugin_cache_refusal(path)
    assert error is not None
    return error


def test_a_plugin_cache_path_names_plugin_version_and_source() -> None:
    error = cache_error("/home/u/.claude/plugins/cache/mk/pl/1.2.3/skills/x/SKILL.md")
    assert error.details == {
        "reason": "plugin_cache",
        "plugin": "pl",
        "version": "1.2.3",
        "source": "~/.claude/plugins/marketplaces/mk",
    }


def test_a_marketplace_path_has_no_plugin_or_version() -> None:
    error = cache_error("/home/u/.claude/plugins/marketplaces/mk/p/SKILL.md")
    assert error.details == {
        "reason": "plugin_cache",
        "source": "~/.claude/plugins/marketplaces/mk",
    }
    assert error.body()["details"].get("plugin") is None


def test_the_cache_rule_applies_anywhere_in_the_path_and_ignores_ascii_case() -> None:
    assert cache_error("/opt/x/.CLAUDE/Plugins/Cache/m/p/v/f.md").details["plugin"] == "p"


@pytest.mark.parametrize(
    "path",
    [
        "/home/u/.claude/plugins/other/m/p/v/f.md",
        "/home/u/.claude/plugin/cache/m/p/v/f.md",
        "/home/u/claude/plugins/cache/m/p/v/f.md",
        "/home/u/.claude/skills/x/SKILL.md",
    ],
)
def test_other_paths_are_not_plugin_cache(path: str) -> None:
    assert targets.plugin_cache_refusal(path) is None


def test_a_shallow_cache_path_is_still_refused_with_nulls() -> None:
    assert cache_error("/h/.claude/plugins/cache/f").details["source"] == (
        "~/.claude/plugins/marketplaces"
    )
    assert "plugin" not in cache_error("/h/.claude/plugins/cache/m/f").details
    assert cache_error("/h/.claude/plugins/cache/m/p/f").details["plugin"] == "p"
    assert "version" not in cache_error("/h/.claude/plugins/cache/m/p/f").details


@pytest.mark.parametrize("bad", ["x y", "a$(b)", "é", "-lead", "a" * 129, "a\\b", "a;b"])
def test_an_odd_component_is_never_echoed(bad: str) -> None:
    error = cache_error(f"/h/.claude/plugins/cache/{bad}/{bad}/{bad}/f.md")
    text = repr(error.envelope())
    assert bad not in text
    assert error.details["source"] == "~/.claude/plugins/marketplaces"


def test_the_plugin_cache_is_checked_before_the_file_is_touched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*_: object) -> int:
        raise AssertionError("opened")

    monkeypatch.setattr(gateway, "open_root_dir", forbidden)
    with pytest.raises(CliError) as caught:
        targets.safe_open("/h/.claude/plugins/cache/m/p/v/f.md", max_bytes=MAX, roots=())
    assert caught.value.details["reason"] == "plugin_cache"


# --- the tier ids and the error mapping --------------------------------------------------------


def test_every_built_in_rule_id_fits_the_schema_pattern() -> None:
    import re

    ids = {
        r for _, r in (*targets.REFUSED_RULES, *targets.SENSITIVE_RULES, *targets.ORDINARY_RULES)
    }
    ids |= {
        targets.RUNTIME_ROOT_RULE,
        targets.XDG_ROOT_RULE,
        targets.EXECUTE_BIT_RULE,
        targets.DEFAULT_RULE,
        "config_refused",
        "config_sensitive",
        "config_ordinary",
        "tier_input_invalid",
    }
    assert all(re.fullmatch(r"[a-z][a-z0-9_]{0,63}", r) for r in ids)


def test_a_bad_target_argument_is_a_usage_error_naming_the_flag() -> None:
    with pytest.raises(CliError) as caught:
        targets.normalize_target("/a/../b", home="/home/u", cwd="/w", field="--target")
    assert caught.value.exit_code == 2
    assert caught.value.details["field"] == "--target"
    assert "/a/../b" not in repr(caught.value.envelope())


def test_decide_tier_fails_closed_on_a_bad_input() -> None:
    with pytest.raises(CliError) as caught:
        targets.decide_tier(
            "/p/x.md",
            home="/home/u",
            executable=False,
            runtime_refused=["relative"],
            xdg_state_home=None,
        )
    assert caught.value.details == {"reason": "refused_target", "rule": "tier_input_invalid"}


# --- review round 1 ----------------------------------------------------------------------------


def test_roots_is_a_required_argument_of_safe_open_and_reopen(work: Path) -> None:
    path = make(work / "a.md")
    with pytest.raises(TypeError):
        targets.safe_open(path, max_bytes=MAX)  # type: ignore[call-arg]
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    with pytest.raises(TypeError):
        targets.reopen(path, first.identity, max_bytes=MAX)  # type: ignore[call-arg]


def test_reopen_of_a_missing_file_is_stale(work: Path) -> None:
    path = make(work / "a.md")
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    os.unlink(path)
    with pytest.raises(CliError) as caught:
        targets.reopen(path, first.identity, max_bytes=MAX, roots=())
    assert caught.value.details == {"reason": "stale"}


def test_reopen_of_a_file_replaced_by_a_directory_is_stale(work: Path) -> None:
    path = make(work / "a.md")
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    os.unlink(path)
    os.mkdir(path)
    with pytest.raises(CliError) as caught:
        targets.reopen(path, first.identity, max_bytes=MAX, roots=())
    assert caught.value.details == {"reason": "stale"}


def test_reopen_still_propagates_other_refusals(work: Path) -> None:
    path = make(work / "a.md")
    first = targets.safe_open(path, max_bytes=MAX, roots=())
    os.chmod(path, 0o666)
    with pytest.raises(CliError) as caught:
        targets.reopen(path, first.identity, max_bytes=MAX, roots=())
    assert caught.value.details["rule"] == "target_world_writable"


@needs_user
def test_an_unstatable_identity_root_fails_closed(home: Path) -> None:
    home.chmod(0o000)  # every ``~/...`` root now fails with EACCES, not ENOENT
    try:
        with pytest.raises(CliError) as caught:
            roots_for(home)
    finally:
        home.chmod(0o755)
    assert caught.value.details == {"reason": "refused_target", "rule": "tier_input_invalid"}


def test_stat_follow_skips_only_a_missing_path(work: Path) -> None:
    assert gateway.stat_follow(str(work / "nope")) is None
    assert gateway.stat_follow(make(work / "f") + "/x") is None  # ENOTDIR
    assert gateway.stat_follow(str(work)) is not None


@needs_user
def test_a_traverse_only_ancestor_is_walkable(work: Path) -> None:
    path = make(work / "t" / "x.md")
    (work / "t").chmod(0o311)
    try:
        assert targets.safe_open(path, max_bytes=MAX, roots=()).data == b"hello\n"
    finally:
        (work / "t").chmod(0o755)


def _eio(*_: object) -> Any:
    raise OSError(5, "I/O error")


def open_fds() -> set[str]:
    return set(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize("name", ["read_fd", "dir_writable"])
def test_an_io_error_after_the_leaf_open_is_unreadable_and_closes_every_fd(
    work: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    path = make(work / "a.md")
    before = open_fds()
    monkeypatch.setattr(gateway, name, _eio)
    assert rule(path) == "unreadable"
    assert open_fds() == before


def test_an_fstat_error_on_the_leaf_is_unreadable_and_closes_every_fd(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make(work / "a.md")
    real = gateway.fstat_fd
    seen: list[int] = []

    def failing(fd: int) -> os.stat_result:
        info = real(fd)
        if stat.S_ISREG(info.st_mode):
            seen.append(fd)
            raise OSError(5, "I/O error")
        return info

    before = open_fds()
    monkeypatch.setattr(gateway, "fstat_fd", failing)
    assert rule(path) == "unreadable"
    assert seen
    assert open_fds() == before


@pytest.mark.parametrize("name", ["cache", "marketplaces"])
def test_a_path_ending_at_the_cache_directory_is_refused(name: str) -> None:
    error = cache_error(f"/h/.claude/plugins/{name}")
    assert error.details["source"] == "~/.claude/plugins/marketplaces"
    assert "plugin" not in error.details


def test_the_plugins_directory_itself_is_not_the_cache() -> None:
    assert targets.plugin_cache_refusal("/h/.claude/plugins") is None


# --- goldens -----------------------------------------------------------------------------------


def check_golden(golden: Any, name: str, error: CliError) -> None:
    envelope = error.envelope()
    schemacheck.assert_valid(envelope, "cli/error.json")
    golden.check_json(f"safe_open/{name}.json", envelope)


def test_goldens_for_each_refusal(
    work: Path, home: Path, golden: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenarios: dict[str, CliError] = {}
    scenarios["missing"] = refusal(str(work / "nope.md"))
    (work / "l").symlink_to(work)
    scenarios["symlink"] = refusal(str(work / "l"))
    (work / "d").mkdir()
    scenarios["not_directory"] = refusal(str(make(work / "f") + "/x.md"))
    scenarios["not_regular"] = refusal(str(work / "d"))
    a = make(work / "a.md")
    os.link(a, work / "b.md")
    scenarios["multiple_links"] = refusal(a)
    scenarios["target_readonly"] = refusal(
        make(work / "ro.md", mode=0o444 if os.geteuid() else 0o644)
    )
    scenarios["special_bits"] = refusal(make(work / "su.md", mode=0o4644))
    scenarios["target_world_writable"] = refusal(make(work / "ww.md", mode=0o666))
    scenarios["target_too_large"] = refusal(make(work / "big.md", "x" * 9), max_bytes=8)
    scenarios["not_utf8"] = refusal(make(work / "u.md", b"\xff"))
    scenarios["nul_byte"] = refusal(make(work / "n.md", b"\x00"))
    scenarios["bare_cr"] = refusal(make(work / "c.md", b"a\rb"))
    scenarios["mixed_line_endings"] = refusal(make(work / "m.md", b"a\nb\r\n"))
    make(home / ".ssh" / "k", "x\n")
    scenarios["ssh_dir"] = refusal(str(home / ".ssh" / "k"), roots=roots_for(home))
    scenarios["plugin_cache"] = cache_error("/h/.claude/plugins/cache/mk/pl/1.0/skills/x.md")
    scenarios["plugin_marketplace"] = cache_error("/h/.claude/plugins/marketplaces/mk/x.md")
    scenarios["xdg_claude_session"] = refusal(
        make(work / "xdg" / "claude-session" / "s", "x\n"),
        roots=roots_for(home, xdg_state_home=str(work / "xdg")),
    )
    make(home / "mine" / "k", "x\n")
    scenarios["config_refused"] = refusal(
        str(home / "mine" / "k"), roots=roots_for(home, refuse=["~/mine/**"])
    )
    scenarios["config_sensitive"] = CliError("refused.refused_target", rule="config_sensitive")
    with pytest.raises(CliError) as bad_root:
        targets.decide_tier(
            "/p/x.md",
            home="/home/u",
            executable=False,
            runtime_refused=["relative"],
            xdg_state_home=None,
        )
    scenarios["tier_input_invalid"] = bad_root.value
    os.mkdir(work / "ww")
    wide = make(work / "ww" / "x.md")
    (work / "ww").chmod(0o777)
    scenarios["unsafe_ancestor"] = refusal(wide)
    (work / "ww").chmod(0o755)
    stale_path = make(work / "stale.md")
    first = targets.safe_open(stale_path, max_bytes=MAX, roots=())
    Path(stale_path).write_text("changed\n")
    with pytest.raises(CliError) as stale:
        targets.reopen(stale_path, first.identity, max_bytes=MAX, roots=())
    scenarios["stale"] = stale.value
    real_read = gateway.read_fd
    monkeypatch.setattr(gateway, "read_fd", _eio)
    scenarios["unreadable"] = refusal(make(work / "io.md"))
    monkeypatch.setattr(gateway, "read_fd", real_read)
    if os.geteuid() != 0:
        os.mkdir(work / "ro")
        ro = make(work / "ro" / "x.md")
        (work / "ro").chmod(0o555)
        scenarios["parent_not_writable"] = refusal(ro)
        (work / "ro").chmod(0o755)
    changed = make(work / "chg.md")
    os.link(changed, work / "chg.keep")  # the old inode stays alive, so the new file differs
    real_open = gateway.open_file_at

    def swap(fd: int, name: str) -> int:
        if name == "chg.md":
            os.unlink(changed)
            Path(changed).write_text("other\n")
        return real_open(fd, name)

    monkeypatch.setattr(gateway, "open_file_at", swap)
    scenarios["changed_during_open"] = refusal(changed)
    monkeypatch.setattr(gateway, "open_file_at", real_open)
    monkeypatch.setattr(gateway, "current_uid", lambda: os.geteuid() + 1)
    scenarios["not_owner"] = refusal(make(work / "own.md"))
    for name, error in scenarios.items():
        if os.geteuid() == 0 and name in ("target_readonly",):
            continue
        check_golden(golden, name, error)


@pytest.mark.parametrize(
    "path",
    ["/home/u/.ssh/id", "/home/u/.config/gh/hosts.yml", "/home/u/.env", "/a/b/credentials.json"],
)
def test_the_two_tier_goldens_validate_against_the_error_schema(path: str) -> None:
    decision = targets.tier_of(
        path, home="/home/u", executable=False, runtime_refused=[], xdg_state_home=None
    )
    envelope = CliError("refused.refused_target", rule=decision.rule).envelope()
    schemacheck.assert_valid(envelope, "cli/error.json")
