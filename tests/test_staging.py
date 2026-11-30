"""Staging: the exact bytes, names, modes, caps, the secret screen and cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import random
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from self_improve import (
    draft,
    gateway,
    prepare,
    prompt,
    resolve,
    secrets,
    staging,
    statedir,
    targets,
)
from self_improve.errors import CliError

from . import schemacheck
from .test_draft import make_cfg, make_launch

PID = "sp-abcd2345"
TARGET = "/work/skills/demo/SKILL.md"
SECRET_TEXT = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"


@pytest.fixture(autouse=True)
def modes(isolated_environment: Path) -> None:
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)


@pytest.fixture
def state() -> statedir.StateDir:
    return statedir.ensure_state_dir()


@pytest.fixture
def screen() -> prepare.Screen:
    return prepare.Screen({}, (), gateway.home_dir())


@pytest.fixture
def cfg() -> Any:
    return make_cfg()


def opened(path: str, text: str | bytes) -> targets.OpenedTarget:
    data = text.encode() if isinstance(text, str) else text
    ident = targets.FileIdentity(
        1, 2, 0o600, os.geteuid(), len(data), hashlib.sha256(data).hexdigest()
    )
    return targets.OpenedTarget(
        path,
        ident,
        data,
        edit_target(data),
        None,  # type: ignore[arg-type]
    )


def edit_target(data: bytes) -> Any:
    from self_improve import edit

    text = data.decode("utf-8", "replace")
    return edit.Target(text=text, ending="\n")


def resolved(path: str = TARGET, text: str | bytes = "# Demo\nBody.\n") -> resolve.Resolved:
    return resolve.Resolved(path, "flag", None, None, "ordinary", "default", opened(path, text))


def ctx(path: str, text: str | bytes = "context\n") -> prepare.ContextFile:
    return prepare.ContextFile(path, True, opened(path, text))


def stage(
    state: statedir.StateDir,
    cfg: Any,
    screen: prepare.Screen,
    *,
    res: resolve.Resolved | None = None,
    context: tuple[prepare.ContextFile, ...] = (),
    run: int = 1,
    **kw: Any,
) -> staging.Staged:
    return staging.stage(
        state,
        proposal_id=PID,
        run=run,
        revision=run,
        resolved=res or resolved(),
        target_class="skill",
        risk="medium",
        context=context,
        cfg=cfg,
        screen=screen,
        **kw,
    )


def listing(state: statedir.StateDir) -> list[str]:
    out: list[str] = []
    for top in ("inputs", "prompts"):
        for path in sorted((state.root / top).rglob("*")):
            out.append(str(path.relative_to(state.root)))
    return out


def request_of(staged: staging.Staged) -> dict[str, Any]:
    return json.loads(Path(staged.inputs_dir, "request.json").read_text())


# --- names --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/a/SKILL.md", "target.md"),
        ("/a/archive.tar.gz", "target.gz"),
        ("/a/Makefile", "target"),
        ("/a/.bashrc", "target"),
        ("/a/x.", "target"),
        ("/a/x." + "e" * 16, "target." + "e" * 16),
        ("/a/x." + "e" * 17, "target"),
        ("/a/x.m d", "target"),
        ("/a/x.é", "target"),
        ("/a/x.md\n", "target"),
        ("/a/x.YAML", "target.YAML"),
        ("/a/x.9", "target.9"),
    ],
)
def test_staged_names_expose_at_most_a_plain_suffix(path: str, expected: str) -> None:
    assert staging.staged_name("target", path) == expected


def test_random_paths_never_leak_into_a_name() -> None:
    rand = random.Random(7)
    alphabet = "ab./ _-é\n\x00:"
    for _ in range(300):
        path = "/" + "".join(rand.choice(alphabet) for _ in range(rand.randint(1, 40)))
        name = staging.staged_name("context-1", path)
        assert name == "context-1" or name.startswith("context-1.")
        assert name.isascii() and "/" not in name and "\n" not in name
        assert len(name) <= len("context-1.") + 16


# --- the staged files ---------------------------------------------------------------------------


def test_files_modes_and_exact_bytes(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    res = resolved(text="# Demo\r\nBody.\r\n")
    staged = stage(state, cfg, screen, res=res, context=(ctx("/w/ref.md", b"ref\n"),))
    root = Path(staged.inputs_dir)
    assert root == state.root / "inputs" / PID / "1"
    assert sorted(p.name for p in root.iterdir()) == ["context-1.md", "request.json", "target.md"]
    assert (root / "target.md").read_bytes() == res.opened.data
    assert (root / "context-1.md").read_bytes() == b"ref\n"
    for directory in (root, root.parent, root.parent.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for file in root.iterdir():
        info = file.stat()
        assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
    assert [Path(p).name for p in staged.input_paths()] == [
        "request.json", "target.md", "context-1.md",
    ]  # fmt: skip
    assert staged.target.sha256 == hashlib.sha256(res.opened.data).hexdigest()


def test_the_staged_target_hash_is_the_hash_of_the_bytes_read_at_the_check(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    res = resolved()
    staged = stage(state, cfg, screen, res=res)
    doc = request_of(staged)
    assert doc["target_sha256"] == res.opened.identity.sha256
    assert (
        hashlib.sha256((Path(staged.inputs_dir) / "target.md").read_bytes()).hexdigest()
        == (doc["target_sha256"])
    )


def test_bytes_that_do_not_match_their_hash_are_refused_and_nothing_is_written(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    good = resolved()
    bad_opened = targets.OpenedTarget(
        good.opened.path,
        good.opened.identity,
        b"other bytes",
        good.opened.target,
        None,
    )
    bad = resolve.Resolved(good.path, "flag", None, None, "ordinary", "default", bad_opened)
    with pytest.raises(CliError) as err:
        stage(state, cfg, screen, res=bad)
    assert err.value.details["rule"] == "target_changed"
    assert listing(state) == []


def test_request_json_validates_against_the_schema_and_matches_golden(
    state: statedir.StateDir,
    cfg: Any,
    screen: prepare.Screen,
    monkeypatch: pytest.MonkeyPatch,
    golden: Any,
) -> None:
    monkeypatch.setattr(gateway, "random_bytes", lambda n: bytes(range(n)))
    staged = stage(
        state, cfg, screen, context=(ctx("/w/a.md"), ctx("/w/b"), ctx("/w/c.tar.gz", "z"))
    )
    doc = request_of(staged)
    assert schemacheck.errors(doc, "slot/request.json") == []
    golden.check("staging_request.json.txt", Path(staged.inputs_dir, "request.json").read_text())
    assert doc["context"] == [
        {"name": "context-1.md", "sha256": hashlib.sha256(b"context\n").hexdigest()},
        {"name": "context-2", "sha256": hashlib.sha256(b"context\n").hexdigest()},
        {"name": "context-3.gz", "sha256": hashlib.sha256(b"z").hexdigest()},
    ]


def test_request_json_has_ids_hashes_counts_and_enums_only(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    secret_path = "/home/someone/private/skills/odd name/SKILL.md"
    staged = stage(
        state, cfg, screen, res=resolved(secret_path), context=(ctx("/h/other dir/file.txt"),)
    )
    text = Path(staged.inputs_dir, "request.json").read_text()
    for needle in ("someone", "private", "odd name", "other dir", "file.txt", "/"):
        assert needle not in text
    for name in os.listdir(staged.inputs_dir):
        assert "someone" not in name and "/" not in name


def test_limits_hold_the_effective_changed_line_cap(
    state: statedir.StateDir, screen: prepare.Screen
) -> None:
    cfg = make_cfg()
    text = "line\n" * 100
    staged = stage(state, cfg, screen, res=resolved(text=text))
    limits = request_of(staged)["limits"]
    assert limits["max_changed_lines"] == 30  # 30% of 100 lines
    assert limits["target_max_bytes"] == cfg.get("limits.target_max_bytes")
    assert limits["max_diff_lines"] == cfg.get("display.max_lines")
    short = stage(state, cfg, screen, res=resolved(text="a\n"), run=2)
    assert request_of(short)["limits"]["max_changed_lines"] == 6


def test_a_fresh_token_for_every_run_and_an_own_directory(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    one = stage(state, cfg, screen, run=1)
    two = stage(state, cfg, screen, run=2)
    assert one.run_token != two.run_token
    assert request_of(two)["run"] == 2 and request_of(one)["run"] == 1
    assert Path(one.inputs_dir) != Path(two.inputs_dir)
    for staged in (one, two):
        assert 16 <= len(staged.run_token) <= 128


def test_the_run_token_and_nothing_else_comes_from_the_random_source(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "random_bytes", lambda n: b"\x01" * n)
    a = stage(state, cfg, screen, run=1)
    b = stage(state, cfg, screen, run=2)
    assert a.run_token == b.run_token  # deterministic given the source
    assert Path(a.inputs_dir, "request.json").read_bytes().replace(b'"run": 1', b'"run": 2') == (
        Path(b.inputs_dir, "request.json").read_bytes()
    ).replace(b'"revision": 2', b'"revision": 1')


# --- the secret screen --------------------------------------------------------------------------


def test_a_secret_in_the_target_refuses_it_and_writes_nothing(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    with pytest.raises(CliError) as err:
        stage(state, cfg, screen, res=resolved(text="x\n" + SECRET_TEXT))
    assert err.value.details["rule"] == secrets.RULE
    assert listing(state) == []


def test_a_masked_value_in_the_target_refuses_it(state: statedir.StateDir, cfg: Any) -> None:
    masked = prepare.Screen({"MY_TOKEN": "tok-abcdefghijkl"}, (), gateway.home_dir())
    with pytest.raises(CliError):
        stage(state, cfg, masked, res=resolved(text="value tok-abcdefghijkl here\n"))


def test_a_context_file_with_a_secret_is_skipped_not_staged(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(
        state, cfg, screen, context=(ctx("/w/bad.md", SECRET_TEXT), ctx("/w/good.md", "ok\n"))
    )
    assert staged.warnings == ("context_skipped",)
    assert [c.name for c in staged.context] == ["context-1.md"]  # contiguous numbering
    assert request_of(staged)["context"][0]["sha256"] == hashlib.sha256(b"ok\n").hexdigest()
    for file in Path(staged.inputs_dir).iterdir():
        assert b"PRIVATE KEY" not in file.read_bytes()


def test_a_context_file_that_is_too_long_to_screen_is_skipped(
    state: statedir.StateDir, screen: prepare.Screen
) -> None:
    cfg = make_cfg()
    big = "a" * (secrets.MAX_TEXT_CHARS + 1)
    staged = stage(state, cfg, screen, context=(ctx("/w/big.md", big),))
    assert staged.warnings == ("context_skipped",) and staged.context == ()


# --- caps ---------------------------------------------------------------------------------------


def test_a_context_file_over_the_per_file_cap_is_skipped(
    state: statedir.StateDir, screen: prepare.Screen
) -> None:
    cfg = make_cfg()
    cap = cfg.get("limits.target_max_bytes")
    staged = stage(
        state, cfg, screen, context=(ctx("/w/big.md", "a" * (cap + 1)), ctx("/w/ok.md", "a" * cap))
    )
    assert staged.warnings == ("context_skipped",)
    assert [c.size for c in staged.context] == [cap]


def test_context_over_the_total_cap_is_left_out_whole_and_marked_truncated(
    state: statedir.StateDir, screen: prepare.Screen
) -> None:
    cfg = make_cfg()
    cap = cfg.get("limits.target_max_bytes")
    files = tuple(ctx(f"/w/f{i}.md", chr(97 + i) * cap) for i in range(3))
    staged = stage(state, cfg, screen, context=files)
    assert staged.warnings == ("context_truncated",)
    assert len(staged.context) == staging.CONTEXT_TOTAL_FACTOR == 2
    for item in staged.context:  # never a cut file: each is whole
        assert item.size == cap


def test_at_most_four_context_files(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    files = tuple(ctx(f"/w/f{i}.md", f"{i}\n") for i in range(6))
    staged = stage(state, cfg, screen, context=files)
    assert len(staged.context) == 4 and staged.warnings == ("context_truncated",)
    assert schemacheck.errors(request_of(staged), "slot/request.json") == []


def test_carried_selection_warnings_join_this_runs(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(
        state,
        cfg,
        screen,
        context=(ctx("/w/bad.md", SECRET_TEXT),),
        carried_warnings=("context_truncated", "bogus"),
    )
    assert staged.warnings == ("context_truncated", "context_skipped")


def test_an_oversized_target_is_refused(state: statedir.StateDir, screen: prepare.Screen) -> None:
    cfg = make_cfg()
    big = "a" * (cfg.get("limits.target_max_bytes") + 1)
    with pytest.raises(CliError) as err:
        stage(state, cfg, screen, res=resolved(text=big))
    assert err.value.details["rule"] == "target_too_large"
    assert listing(state) == []


def test_context_bytes_changed_after_the_check_are_skipped(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    good = ctx("/w/x.md", "one\n")
    tampered = prepare.ContextFile(
        good.path,
        True,
        targets.OpenedTarget(good.path, good.opened.identity, b"two\n", good.opened.target, None),
    )
    staged = stage(state, cfg, screen, context=(tampered,))
    assert staged.context == () and staged.warnings == ("context_skipped",)


# --- no links, nothing outside -----------------------------------------------------------------


def test_a_symlinked_inputs_directory_is_refused_and_nothing_is_written_through_it(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (state.root / "inputs").rmdir()
    os.symlink(outside, state.root / "inputs")
    with pytest.raises(OSError):
        stage(state, cfg, screen)
    assert list(outside.iterdir()) == []


def test_a_symlinked_proposal_directory_is_refused(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    os.symlink(outside, state.root / "inputs" / PID)
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)
    assert list(outside.iterdir()) == []


def test_a_symlinked_prompts_proposal_directory_is_refused(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    os.symlink(outside, state.root / "prompts" / PID)
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("top", ["inputs", "prompts"])
def test_a_wrong_mode_proposal_directory_is_a_staging_error(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, top: str
) -> None:
    (state.root / top / PID).mkdir(mode=0o700)
    (state.root / top / PID).chmod(0o755)
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)


def test_a_stale_run_directory_is_replaced_not_a_bare_file_exists_error(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    (state.root / "inputs" / PID).mkdir(mode=0o700)
    stale = state.root / "inputs" / PID / "1"
    stale.mkdir(mode=0o700)
    (stale / "request.json").write_text("old")
    (stale / "left-over.txt").write_text("old")
    staged = stage(state, cfg, screen)
    assert sorted(p.name for p in Path(staged.inputs_dir).iterdir()) == [
        "request.json", "target.md",
    ]  # fmt: skip
    assert request_of(staged)["proposal_id"] == PID
    staged.cleanup()
    assert listing(state) == [f"inputs/{PID}"]  # the proposal directory was not ours


def test_a_stale_prompt_file_is_replaced(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    stale = state.root / "prompts" / PID
    stale.mkdir(parents=True, mode=0o700)
    (stale / "run-1.md").write_text("old")
    staged = stage(state, cfg, screen)
    path = staged.write_prompt("draft", candidate=snapshot())
    assert "old" not in Path(path).read_text()
    staged.cleanup()
    assert Path(path).exists() is False


def test_a_stale_run_directory_with_a_subdirectory_is_refused_cleanly(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    (state.root / "inputs" / PID).mkdir(mode=0o700)
    stale = state.root / "inputs" / PID / "1"
    stale.mkdir(mode=0o700)
    (stale / "sub").mkdir(mode=0o700)
    (stale / "request.json").write_text("old")
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)
    assert (stale / "sub").is_dir()  # nothing of it was followed or removed beyond files


def test_a_stale_run_directory_that_is_a_link_is_refused_and_not_followed(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (outside / "keep").write_text("keep")
    (state.root / "inputs" / PID).mkdir(mode=0o700)
    os.symlink(outside, state.root / "inputs" / PID / "1")
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)
    assert (outside / "keep").read_text() == "keep"


def test_a_pre_planted_link_in_the_run_directory_is_refused_not_followed(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (state.root / "inputs" / PID).mkdir(mode=0o700)
    run_dir = state.root / "inputs" / PID / "1"
    run_dir.mkdir(mode=0o700)
    os.symlink(victim, run_dir / "request.json")
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)
    assert victim.read_text() == "keep"
    assert (run_dir / "request.json").is_symlink()


def test_a_stale_prompt_that_is_not_a_regular_file_is_refused(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen, tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (state.root / "prompts" / PID).mkdir(mode=0o700)
    os.symlink(victim, state.root / "prompts" / PID / "run-1.md")
    with pytest.raises(staging.StagingError):
        stage(state, cfg, screen)
    assert victim.read_text() == "keep"


def test_a_state_subdirectory_with_the_wrong_mode_is_refused(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    (state.root / "inputs").chmod(0o755)
    with pytest.raises(OSError):
        stage(state, cfg, screen)
    assert listing(state) == []


# --- the prompt file and the launch flags ------------------------------------------------------


def snapshot() -> dict[str, Any]:
    return {
        "target_class": "skill",
        "target_hint": "demo",
        "proposal": "Add a rule.",
        "findings": [{"id": "f1", "title": "t", "detail": "d"}],
        "risk": "medium",
        "sessions": ["s1"],
    }


def test_the_prompt_file_is_private_and_under_the_proposal_directory(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(state, cfg, screen)
    path = staged.write_prompt("draft", candidate=snapshot())
    assert Path(path) == state.root / "prompts" / PID / "run-1.md"
    info = Path(path).stat()
    assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
    assert stat.S_IMODE(Path(path).parent.stat().st_mode) == 0o700
    text = Path(path).read_text()
    assert "inputs/1" in text and "work/summary.md" in text and PID in text
    assert str(state.root) not in text  # session-relative: no absolute path of this machine
    with pytest.raises(FileExistsError):
        staged.write_prompt("draft", candidate=snapshot())


def test_a_revision_prompt_carries_the_instruction(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(state, cfg, screen, run=2)
    path = staged.write_prompt("revise", candidate=snapshot(), instruction="Shorter.")
    assert Path(path).name == "run-2.md" and "Shorter." in Path(path).read_text()


def test_launch_flags_go_through_draft_launch_flags_with_only_paths_and_ids(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    launch = make_launch()
    staged = stage(state, cfg, screen, context=(ctx("/w/r.md"),))
    with pytest.raises(staging.StagingError):
        staged.launch_flags(launch)  # no prompt yet
    path = staged.write_prompt("draft", candidate=snapshot())
    flags = staged.launch_flags(launch, labels=["k=v"])
    assert flags == draft.launch_flags(
        launch,
        prompt_file=path,
        input_files=staged.input_paths(),
        proposal_id=PID,
        labels=["k=v"],
    )
    assert flags.count("--input-file") == 3 and "--prompt-file" in flags
    resume = staged.launch_flags(launch, resume=True)
    assert "--cwd" not in resume and "--label" not in resume
    # no staged text in any argument: every value is a path, a fixed word, a config value or an id
    assert not [f for f in flags if "Demo" in f or "Body" in f or "Add a rule" in f]


# --- cleanup ------------------------------------------------------------------------------------


def test_cleanup_removes_every_file_and_directory(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(state, cfg, screen, context=(ctx("/w/r.md"),))
    staged.write_prompt("draft", candidate=snapshot())
    assert listing(state) != []
    staged.cleanup()
    assert listing(state) == []
    staged.cleanup()  # idempotent
    assert staged.prompt_path is None


def test_cleanup_keeps_other_runs_and_unknown_files(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    one = stage(state, cfg, screen, run=1)
    two = stage(state, cfg, screen, run=2)
    stranger = Path(two.inputs_dir, "stranger.txt")
    stranger.write_text("not ours")
    one.cleanup()
    assert Path(two.inputs_dir, "request.json").exists()
    two.cleanup()
    assert stranger.read_text() == "not ours"  # only the names this module created are removed
    assert Path(two.inputs_dir).is_dir()


def test_a_failure_while_writing_removes_what_was_written(
    state: statedir.StateDir,
    cfg: Any,
    screen: prepare.Screen,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = gateway.write_private_file_at
    calls: list[str] = []

    def flaky(dir_fd: int, name: str, data: bytes) -> None:
        calls.append(name)
        if len(calls) == 2:
            raise OSError("disk full")
        real(dir_fd, name, data)

    monkeypatch.setattr(gateway, "write_private_file_at", flaky)
    with pytest.raises(OSError):
        stage(state, cfg, screen)
    assert listing(state) == []


def test_a_failed_run_cleans_up_through_a_finally(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(state, cfg, screen)
    staged.write_prompt("draft", candidate=snapshot())
    with pytest.raises(RuntimeError):
        try:
            raise RuntimeError("the run failed")
        finally:
            staged.cleanup()
    assert listing(state) == []


def test_cleanup_keeps_proposal_directories_it_did_not_create(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    (state.root / "inputs" / PID).mkdir(mode=0o700)
    (state.root / "prompts" / PID).mkdir(mode=0o700)
    staged = stage(state, cfg, screen)
    staged.write_prompt("draft", candidate=snapshot())
    staged.cleanup()
    assert listing(state) == [f"inputs/{PID}", f"prompts/{PID}"]


def test_cleanup_removes_proposal_directories_it_created(
    state: statedir.StateDir, cfg: Any, screen: prepare.Screen
) -> None:
    staged = stage(state, cfg, screen)
    staged.write_prompt("draft", candidate=snapshot())
    staged.cleanup()
    assert listing(state) == []


# --- request.json checks ------------------------------------------------------------------------


def valid_request() -> dict[str, Any]:
    return {
        "proposal_id": PID,
        "run_token": "A" * 32,
        "revision": 1,
        "run": 1,
        "target_name": "target.md",
        "target_sha256": "0" * 64,
        "target_class": "skill",
        "risk": "high",
        "limits": {
            "max_pairs": 20, "new_text_max_bytes": 100, "target_max_bytes": 1000,
            "max_changed_ratio": 0.3, "max_changed_lines": 6, "max_diff_lines": 600,
        },
        "context": [{"name": "context-1.md", "sha256": "1" * 64}],
    }  # fmt: skip


def mutate(doc: dict[str, Any], fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    fn(doc)
    return doc


BAD = [
    lambda d: d.pop("risk"),
    lambda d: d.update(extra=1),
    lambda d: d.update(run_token="short"),
    lambda d: d.update(run_token="A" * 32 + "\n"),
    lambda d: d.update(target_name="target/../x"),
    lambda d: d.update(target_name="target.md\n"),
    lambda d: d.update(target_sha256="G" * 64),
    lambda d: d.update(risk="low"),
    lambda d: d.update(target_class="other"),
    lambda d: d.update(run=0),
    lambda d: d.update(run=True),
    lambda d: d["limits"].update(max_changed_lines=5),
    lambda d: d["limits"].update(extra=1),
    lambda d: d["context"].append({"name": "context-5.md", "sha256": "1" * 64}),
    lambda d: d["context"][0].update(name="context-1.m d"),
    lambda d: d.update(context=[valid_request()["context"][0]] * 5),
]


def test_a_valid_request_passes_both_checks() -> None:
    staging.check_request(valid_request())
    assert schemacheck.errors(valid_request(), "slot/request.json") == []


@pytest.mark.parametrize("fn", BAD)
def test_a_bad_request_fails_the_hand_check_and_the_schema(fn: Callable[..., None]) -> None:
    doc = mutate(valid_request(), fn)
    with pytest.raises(staging.StagingError):
        staging.check_request(doc)
    assert schemacheck.errors(doc, "slot/request.json") != []


def test_the_prompt_and_staging_share_one_template_reading() -> None:
    assert prompt.PLACEHOLDERS == (
        "run",
        "inputs_dir",
        "proposal_id",
        "summary_file",
    )


# --- the gateway functions and packaging --------------------------------------------------------


def test_gateway_private_files_are_exclusive_0600_and_complete(tmp_path: Path) -> None:
    base = tmp_path / "d"
    base.mkdir(mode=0o700)
    fd = gateway.open_private_dir(str(base))
    try:
        gateway.write_private_file_at(fd, "f", b"x" * 200_000)
        assert (base / "f").read_bytes() == b"x" * 200_000
        assert stat.S_IMODE((base / "f").stat().st_mode) == 0o600
        with pytest.raises(FileExistsError):
            gateway.write_private_file_at(fd, "f", b"y")
        for bad in ("a/b", "", ".", ".."):
            with pytest.raises(ValueError):
                gateway.write_private_file_at(fd, bad, b"y")
        gateway.unlink_at(fd, "f")
        gateway.unlink_at(fd, "f")  # absent is fine
        sub = gateway.make_private_dir_at(fd, "s")
        gateway.close_fd(sub)
        with pytest.raises(FileExistsError):
            gateway.make_private_dir_at(fd, "s")
        assert gateway.rmdir_at(fd, "s") is True and gateway.rmdir_at(fd, "s") is False
    finally:
        gateway.close_fd(fd)


def test_gateway_refuses_a_group_readable_or_foreign_directory(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o750)
    loose.chmod(0o750)
    with pytest.raises(OSError):
        gateway.open_private_dir(str(loose))
    link = tmp_path / "link"
    os.symlink(loose, link)
    with pytest.raises(OSError):
        gateway.open_private_dir(str(link))


def test_a_non_empty_directory_is_not_removed(tmp_path: Path) -> None:
    base = tmp_path / "d"
    base.mkdir(mode=0o700)
    (base / "keep").mkdir(mode=0o700)
    (base / "keep" / "f").write_text("x")
    fd = gateway.open_private_dir(str(base))
    try:
        assert gateway.rmdir_at(fd, "keep") is False
    finally:
        gateway.close_fd(fd)
    assert (base / "keep" / "f").exists()


def test_wheel_ships_the_prompt_templates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import zipfile

    import hatchling.build

    root = Path(__file__).resolve().parent.parent
    monkeypatch.chdir(root)
    name = hatchling.build.build_wheel(str(tmp_path))
    with zipfile.ZipFile(tmp_path / name) as wheel:
        for kind in ("draft", "revise"):
            shipped = wheel.read(f"self_improve/prompts/{kind}.md")
            assert shipped == (root / "src/self_improve/prompts" / f"{kind}.md").read_bytes()
