"""``propose`` up to the model step, through the CLI, against a real store and the fakes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, leases, proposals, sigexit, store
from self_improve.cli import main
from self_improve.commands import cmd_propose

from . import schemacheck
from .fakes import FakeScript
from .golden import Golden
from .test_draft import good_doc, make_launch
from .test_retro import listing as retro_listing
from .test_retro import row as retro_row

RETRO = "ra-abcdefgh"
SECRET = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"


def candidate(cid: str, hint: str = "example skill", cls: str = "skill") -> dict[str, Any]:
    return {
        "id": cid,
        "target_class": cls,
        "target_hint": hint,
        "proposal": "Synthetic proposal text.",
        "findings": ["f1"],
        "risk": "medium",
        "sessions": ["s1"],
    }


@pytest.fixture(autouse=True)
def modes(isolated_environment: Path) -> None:
    for sub in ("", ".config"):
        (isolated_environment / sub).chmod(0o700)


@pytest.fixture
def fake(fake_script: FakeScript) -> FakeScript:
    """The fakes, with a launch plan that passes the check for the default config."""
    fake_script.script("claude-session", "start_dry_run", {"doc": good_doc(make_launch())})
    return fake_script


def set_candidates(fake: FakeScript, *cands: dict[str, Any]) -> None:
    fake.script("session-audit", "retro_show", {"doc": {"candidates": list(cands)}})


@pytest.fixture
def work(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    root.mkdir(mode=0o700)
    return root


def skill(work: Path, name: str = "demo", text: str = "# Demo\nBody.\n") -> Path:
    path = work / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def write_config(home: Path, document: str) -> None:
    directory = home / ".config" / "self-improve"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    (directory / "config.yaml").write_text(textwrap.dedent(document))
    (directory / "config.yaml").chmod(0o600)


def cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any, str]:
    capsys.readouterr()
    code = main(["propose", *argv, "--json"])
    out = capsys.readouterr()
    text = out.out.strip()
    return code, (json.loads(text) if text else None), out.err


class Step:
    """A stand-in for the model step that records what it was handed.

    It finishes a row the way the real step will: ``ready`` (one replacement, plan and post
    hashes) for the candidates in ``ready``, ``no_change`` (post hash equal to the target's)
    for the others. Both ran one session and made one revision.
    """

    def __init__(self, ready: tuple[str, ...] = ()) -> None:
        self.ready = ready
        self.seen: list[Any] = []

    def __call__(self, prepared: Any) -> None:
        self.seen.append(prepared)
        text = prepared.resolved.opened.target.text
        common = {"revision": 1, "runs": 1}
        if prepared.row.data["candidate_id"] in self.ready:
            edited = text.replace("Body.", "Better body.")
            event = "draft_ready"
            fields = {
                **common,
                "outcome": "edit",
                "rationale": "The body can say more.",
                "replacements": [{"old": "Body.", "new": "Better body."}],
                "plan_sha256": hashlib.sha256(b"plan:" + edited.encode()).hexdigest(),
                "post_sha256": hashlib.sha256(edited.encode()).hexdigest(),
            }
        else:
            event = "draft_no_change"
            fields = {
                **common,
                "outcome": "no_change",
                "rationale": "Nothing to change.",
                "post_sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
        with prepared.db.write() as tx:
            proposals.transition(tx, prepared.row.id, event, lease=prepared.lease, fields=fields)
        leases.release(prepared.db, prepared.lease)


@pytest.fixture
def step(monkeypatch: pytest.MonkeyPatch) -> Step:
    s = Step()
    monkeypatch.setattr(cmd_propose, "model_step", s)
    return s


def rows(columns: str = "state") -> list[tuple[Any, ...]]:
    with store.open_store() as db:
        return db.conn.execute(f"SELECT {columns} FROM proposals ORDER BY candidate_id").fetchall()


def slots() -> int:
    with store.open_store() as db:
        return db.conn.execute("SELECT COALESCE(SUM(count), 0) FROM draft_slots").fetchone()[0]


def valid(doc: Any) -> None:
    for p in doc.get("proposals", []):
        assert schemacheck.errors(p, "defs.json#/$defs/proposal") == []
    assert schemacheck.errors(doc, "cli/propose.json") == []


# --- stored without a model run -----------------------------------------------------------------


def test_unresolved_is_stored_with_no_model_run_and_no_slot(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 0 and doc["error"] is None
    assert [p["state"] for p in doc["proposals"]] == ["unresolved"]
    assert doc["proposals"][0]["source"] is None and doc["proposals"][0]["target"] is None
    valid(doc)
    assert slots() == 0 and step.seen == []
    assert fake.calls("claude-session") == [] or all(
        c["step"] in ("version", "start_dry_run") for c in fake.calls("claude-session")
    )
    assert not [c for c in fake.calls("claude-session") if c["step"] == "start"]


def test_refused_target_is_stored_with_the_rule(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = work / ".env"
    env.write_text("A=1\n")
    code, doc, err = cli(capsys, RETRO, "--candidate", "c1", "--target", str(env))
    assert code == 20
    p = doc["proposals"][0]
    assert p["state"] == "refused" and p["reason"] == "refused_target"
    assert p["refusal"]["rule"] == "env_file" and p["target"]["sha256"] is None
    assert doc["error"]["details"] == {"reason": "refused_target", "rule": "env_file"}
    valid(doc)
    assert slots() == 0 and step.seen == []
    assert "env_file" in err


def test_missing_target_is_refused_missing(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(work / "SKILL.md"))
    assert code == 20 and doc["proposals"][0]["refusal"]["rule"] == "missing"


def test_plugin_cache_is_refused_with_its_source(
    fake: FakeScript, isolated_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = isolated_environment / ".claude/plugins/cache/mk/pl/1.0.0/skills/x/SKILL.md"
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 20
    assert doc["proposals"][0]["reason"] == "plugin_cache"
    refusal = doc["proposals"][0]["refusal"]
    assert refusal["rule"] == "plugin_cache" and refusal["plugin"] == "pl"
    assert doc["error"]["details"]["reason"] == "plugin_cache"
    valid(doc)


@pytest.mark.parametrize("text", [SECRET, "token ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8\n"])
def test_a_secret_in_the_target_is_refused_and_stored(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    path = skill(work, text=text)
    code, doc, err = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 20 and doc["proposals"][0]["state"] == "refused"
    assert doc["proposals"][0]["refusal"]["rule"] == "contains_secret"
    assert doc["proposals"][0]["target"]["sha256"] is None
    assert "BEGIN" not in err and "BEGIN" not in json.dumps(doc)
    assert slots() == 0 and step.seen == []


def test_a_masked_environment_value_in_the_target_is_refused(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MY_API_TOKEN", "zq9-masked-value-1234567890")
    path = skill(work, text="use zq9-masked-value-1234567890 here\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 20 and doc["proposals"][0]["refusal"]["rule"] == "contains_secret"


def test_oversized_target_is_refused_before_the_screen(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work, text="x" * 300_000)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 20 and doc["proposals"][0]["refusal"]["rule"] == "target_too_large"


def test_a_symlink_target_is_refused(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    real = skill(work)
    link = work / "link.md"
    link.symlink_to(real)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(link))
    assert code == 20 and doc["proposals"][0]["refusal"]["rule"] == "symlink"


# --- drafting rows and the hand-off -------------------------------------------------------------


def test_a_resolved_candidate_is_handed_to_the_model_step(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--label", "k=v")
    assert code == 0 and doc["proposals"][0]["state"] == "no_change"
    (prepared,) = step.seen
    assert prepared.row.state == "drafting" and prepared.lease.object_id == prepared.row.id
    assert prepared.resolved.path == str(path) and prepared.resolved.tier == "ordinary"
    assert prepared.resolved.opened.target.text == "# Demo\nBody.\n"
    assert prepared.context == () and prepared.budget.remaining > 0
    assert slots() == 1
    labels = doc["proposals"][0]["labels"]
    assert labels == ["retro=" + RETRO, "candidate=c1", "owner=self-improve", "kind=improve", "k=v"]
    assert doc["proposals"][0]["source"] == "flag"
    valid(doc)


def test_without_artifact_validation_a_done_run_fails_the_row_closed(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 12 and doc["error"]["details"]["reason"] == "artifact_invalid"
    assert doc["proposals"][0]["state"] == "failed"
    with store.open_store() as db:
        assert db.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 0
    assert [c["step"] for c in fake.calls("claude-session")].count("start") == 1


def test_sensitive_target_is_drafted_with_its_tier(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = work / "notes.txt"
    path.write_text("hello\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 0 and doc["proposals"][0]["target"]["tier"] == "sensitive"


def test_the_launch_plan_is_checked_once_per_call(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = skill(work, "a"), skill(work, "b")
    write_config(
        Path(os.environ["HOME"]),
        f"""
        targets:
          - {{path: "{a}", class: skill, name: alpha}}
          - {{path: "{b}", class: skill, name: beta}}
        """,
    )
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "beta"))
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 0
    assert [p["state"] for p in doc["proposals"]] == ["no_change", "no_change"]
    assert [p["source"] for p in doc["proposals"]] == ["config", "config"]
    assert len([c for c in fake.calls("claude-session") if c["step"] == "start_dry_run"]) == 1
    assert len([c for c in fake.calls("session-audit") if c["step"] == "retro_show"]) == 1


def test_a_failed_launch_plan_stores_no_row_for_a_drafting_candidate(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("claude-session", "start_dry_run", {"exit": 12})
    path = skill(work)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 12 and doc["proposals"] == [] and slots() == 0
    assert rows() == []


def test_an_unresolved_candidate_is_stored_even_when_the_launch_plan_fails(
    fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("claude-session", "start_dry_run", {"exit": 12})
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 0 and doc["proposals"][0]["state"] == "unresolved"


# --- context files ------------------------------------------------------------------------------


def test_explicit_context_outside_ordinary_exits_20_with_no_row(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    notes = work / "notes.txt"
    notes.write_text("x\n")
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target), "--context-file", str(notes)
    )
    assert code == 20
    assert doc["error"]["details"] == {"reason": "refused_target", "rule": "context_tier"}
    assert doc["proposals"] == [] and rows() == [] and slots() == 0 and step.seen == []
    valid(doc)


@pytest.mark.parametrize(
    ("name", "text", "rule"),
    [("CLAUDE.md", SECRET, "contains_secret"), ("CLAUDE.md", "y" * 300_000, "target_too_large")],
)
def test_explicit_context_with_a_secret_or_over_the_cap_exits_20(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    text: str,
    rule: str,
) -> None:
    target = skill(work)
    ctx = work / name
    ctx.write_text(text)
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target), "--context-file", str(ctx)
    )
    assert code == 20 and doc["error"]["details"]["rule"] == rule and rows() == []


def test_explicit_context_missing_or_refused_tier_exits_20(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target),
        "--context-file", str(work / "gone.md"),
    )  # fmt: skip
    assert code == 20 and doc["error"]["details"]["rule"] == "missing" and rows() == []


def two_skills(fake: FakeScript, work: Path) -> tuple[Path, Path]:
    a, b = skill(work, "a"), skill(work, "b")
    write_config(
        Path(os.environ["HOME"]),
        f"""
        targets:
          - {{path: "{a}", class: skill, name: alpha}}
          - {{path: "{b}", class: skill, name: beta}}
        """,
    )
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "beta"))
    return a, b


def test_explicit_context_failure_is_every_drafting_candidates_error_with_no_row(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    two_skills(fake, work)
    bad = work / "notes.txt"
    bad.write_text("x\n")
    code, doc, _ = cli(capsys, RETRO, "--all", "--context-file", str(bad))
    assert code == 20 and rows() == [] and slots() == 0 and step.seen == []
    assert doc["error"]["details"] == {"reason": "refused_target", "rule": "context_tier"}


def test_a_bad_context_file_does_not_stop_an_unresolved_candidate(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = work / "notes.txt"
    bad.write_text("x\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--context-file", str(bad))
    assert code == 0 and [p["state"] for p in doc["proposals"]] == ["unresolved"]
    assert rows() == [("unresolved",)]


def test_a_bad_context_file_does_not_stop_an_existing_proposal(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    _, first, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    bad = work / "notes.txt"
    bad.write_text("x\n")
    code, again, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(path), "--context-file", str(bad)
    )
    assert code == 0 and again["proposals"][0]["id"] == first["proposals"][0]["id"]
    assert len(rows()) == 1


def test_a_bad_context_file_does_not_hide_an_unknown_candidate(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = work / "notes.txt"
    bad.write_text("x\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c9", "--context-file", str(bad))
    assert code == 10 and doc["error"]["code"] == "not_found"


def test_a_bad_context_file_does_not_stop_a_refused_target_row(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = work / ".env"
    env.write_text("A=1\n")
    bad = work / "notes.txt"
    bad.write_text("x\n")
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(env), "--context-file", str(bad)
    )
    assert code == 20 and doc["proposals"][0]["state"] == "refused"
    assert doc["error"]["details"]["rule"] == "env_file"


def test_a_bad_context_file_fails_only_the_candidates_that_reach_step_7(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill(work, "a")
    write_config(
        Path(os.environ["HOME"]),
        f'targets:\n  - {{path: "{work / "skills/a/SKILL.md"}", class: skill, name: alpha}}\n',
    )
    set_candidates(fake, candidate("c1", "nothing"), candidate("c2", "alpha"))
    bad = work / "notes.txt"
    bad.write_text("x\n")
    code, doc, _ = cli(capsys, RETRO, "--all", "--context-file", str(bad))
    assert code == 20 and [p["candidate_id"] for p in doc["proposals"]] == ["c1"]
    assert rows("candidate_id, state") == [("c1", "unresolved")]


def test_a_refused_tier_context_file_reports_the_tier_rule(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    env = work / ".env"
    env.write_text("A=1\n")
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target), "--context-file", str(env)
    )
    assert code == 20
    assert doc["error"]["details"] == {"reason": "refused_target", "rule": "context_tier"}
    assert rows() == []


@pytest.mark.parametrize("name", ["ctx-gone.md"])
def test_a_context_check_failure_keeps_its_own_rule(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    target = skill(work)
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target),
        "--context-file", str(work / name),
    )  # fmt: skip
    assert code == 20 and doc["error"]["details"]["rule"] == "missing"


def test_context_order_and_truncation(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    refs = target.parent / "references"
    refs.mkdir()
    for name in ("d.md", "b.md", "a.md", "c.md", "e.md"):
        (refs / name).write_text(f"# {name}\n")
    (refs / "notes.txt").write_text("not markdown\n")
    (refs / "sub.md").mkdir()
    (refs / "link.md").symlink_to(refs / "a.md")
    explicit = work / "CLAUDE.md"
    explicit.write_text("# house style\n")
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target),
        "--context-file", str(explicit),
    )  # fmt: skip
    assert code == 0
    (prepared,) = step.seen
    assert [c.path for c in prepared.context] == [
        str(explicit), str(refs / "a.md"), str(refs / "b.md"), str(refs / "c.md"),
    ]  # fmt: skip
    assert [c.explicit for c in prepared.context] == [True, False, False, False]
    assert prepared.warnings == ("context_truncated",)
    assert doc["proposals"][0]["warnings"] == ["context_truncated"]
    assert doc["proposals"][0]["context_paths"] == [str(explicit)]
    assert doc["warnings"] == []
    valid(doc)


def test_no_truncation_warning_when_no_later_reference_would_be_accepted(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    refs = target.parent / "references"
    refs.mkdir()
    for name in ("a.md", "b.md", "c.md"):
        (refs / name).write_text(f"# {name}\n")
    (refs / "d.md").write_text(SECRET)
    (refs / "e.md").write_text("z" * 300_000)
    explicit = work / "CLAUDE.md"
    explicit.write_text("# house style\n")
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target),
        "--context-file", str(explicit),
    )  # fmt: skip
    assert code == 0 and len(step.seen[0].context) == 4
    assert doc["proposals"][0]["warnings"] == []


def test_four_explicit_files_leave_no_room_for_references(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    (target.parent / "references").mkdir()
    (target.parent / "references" / "a.md").write_text("# a\n")
    files = []
    for i in range(4):
        f = work / f"x{i}" / "CLAUDE.md"
        f.parent.mkdir()
        f.write_text("# c\n")
        files += ["--context-file", str(f)]
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(target), *files)
    assert code == 0 and len(step.seen[0].context) == 4
    assert doc["proposals"][0]["warnings"] == ["context_truncated"]


def test_an_automatic_context_file_that_fails_is_skipped_not_failed(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    refs = target.parent / "references"
    refs.mkdir()
    (refs / "a.md").write_text(SECRET)
    (refs / "b.md").write_text("# ok\n")
    (refs / "c.md").write_text("z" * 300_000)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(target))
    assert code == 0
    assert [Path(c.path).name for c in step.seen[0].context] == ["b.md"]
    assert doc["proposals"][0]["warnings"] == ["context_skipped"]
    assert doc["warnings"] == ["context_skipped"]
    valid(doc)


def test_no_automatic_context_for_a_target_not_named_skill_md(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = work / "CLAUDE.md"
    target.write_text("# c\n")
    (work / "references").mkdir()
    (work / "references" / "a.md").write_text("# a\n")
    code, _doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(target))
    assert code == 0 and step.seen[0].context == ()


def test_a_symlinked_references_directory_is_skipped(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    real = work / "elsewhere"
    real.mkdir()
    (real / "a.md").write_text("# a\n")
    (target.parent / "references").symlink_to(real)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(target))
    assert code == 0 and step.seen[0].context == ()
    assert doc["proposals"][0]["warnings"] == ["context_skipped"]


def test_duplicate_and_overlong_context_flags_are_usage_errors(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = work / "CLAUDE.md"
    ctx.write_text("# c\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--context-file", str(ctx),
                       "--context-file", str(ctx))  # fmt: skip
    assert code == 2 and doc["error"]["details"]["field"] == "--context-file"
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--context-file", "rel/../x.md")
    assert code == 2 and rows() == []


# --- multi-candidate results --------------------------------------------------------------------


def mixed(fake: FakeScript, work: Path) -> None:
    ready = skill(work, "alpha")
    quiet = skill(work, "beta")
    env = work / ".env"
    env.write_text("A=1\n")
    write_config(
        Path(os.environ["HOME"]),
        f"""
        targets:
          - {{path: "{ready}", class: skill, name: alpha}}
          - {{path: "{env}", class: config, name: envfile}}
          - {{path: "{quiet}", class: skill, name: beta}}
        """,
    )
    set_candidates(
        fake,
        candidate("c1", "alpha"),
        candidate("c2", "nothing matches this"),
        candidate("c3", "envfile", "config"),
        candidate("c4", "beta"),
    )


def scrub(doc: dict[str, Any], work: Path) -> dict[str, Any]:
    text = json.dumps(doc, sort_keys=True).replace(str(work), "<work>")
    text = text.replace(os.environ["HOME"], "<home>")
    out = json.loads(text)
    for p in out["proposals"]:
        for key in ("id", "created_at", "updated_at", "finished_at", "drafted_at"):
            if p.get(key):
                p[key] = "<" + key + ">"
        if p.get("target") and p["target"].get("sha256"):
            p["target"]["sha256"] = "<sha>"
    return out


def test_mixed_ready_unresolved_refused_and_no_change_golden(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    golden: Golden,
) -> None:
    monkeypatch.setattr(cmd_propose, "model_step", Step(ready=("c1",)))
    mixed(fake, work)
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 20
    assert [p["state"] for p in doc["proposals"]] == ["ready", "unresolved", "refused", "no_change"]
    assert doc["error"]["details"] == {"reason": "refused_target", "rule": "env_file"}
    valid(doc)
    golden.check_json("propose_mixed.json", scrub(doc, work))


def test_the_first_non_zero_candidate_code_wins_in_candidate_order(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mixed(fake, work)  # no step installed: c1 fails (12) before c3 is refused (20)
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 12 and doc["error"]["details"]["reason"] == "artifact_invalid"
    assert [p["state"] for p in doc["proposals"]] == ["failed", "unresolved", "refused", "failed"]


def test_a_missing_candidate_is_that_candidates_error_only(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c9", "--candidate", "c1")
    assert code == 10 and doc["error"]["code"] == "not_found"
    assert [p["candidate_id"] for p in doc["proposals"]] == ["c1"]


def test_all_on_a_retro_without_candidates_is_exit_22(
    fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    set_candidates(fake)
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 22 and doc["error"]["details"]["reason"] == "no_candidates"
    assert doc["proposals"] == [] and rows() == []


def test_daily_limit_skips_every_later_candidate(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1")
    a, b = skill(work, "a"), skill(work, "b")
    write_config(
        Path(os.environ["HOME"]),
        f"""
        targets:
          - {{path: "{a}", class: skill, name: alpha}}
          - {{path: "{b}", class: skill, name: beta}}
        """,
    )
    set_candidates(
        fake, candidate("c1", "alpha"), candidate("c2", "beta"), candidate("c3", "nothing")
    )
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 20 and doc["error"]["details"]["reason"] == "daily_limit"
    assert [p["candidate_id"] for p in doc["proposals"]] == ["c1"]
    assert doc["skipped"] == [{"candidate": "c3", "reason": "daily_limit"}]
    assert len(rows()) == 1 and slots() == 1
    valid(doc)


# --- dedupe and --again -------------------------------------------------------------------------


def test_a_second_call_returns_the_existing_proposal(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    _, first, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    code, second, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 0 and second["proposals"][0]["id"] == first["proposals"][0]["id"]
    assert len(step.seen) == 1 and slots() == 1


def test_again_makes_a_new_proposal_and_reuses_the_target(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--again")
    assert code == 0 and len(rows()) == 2 and len(step.seen) == 2
    assert doc["proposals"][0]["target"]["path"] == str(path)
    assert doc["proposals"][0]["source"] == "flag"


def test_again_of_a_config_target_whose_entry_is_gone_is_refused(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work, "alpha")
    home = Path(os.environ["HOME"])
    write_config(home, f'targets:\n  - {{path: "{path}", class: skill, name: alpha}}\n')
    set_candidates(fake, candidate("c1", "alpha"))
    cli(capsys, RETRO, "--candidate", "c1")
    write_config(home, "targets: []\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--again")
    assert code == 20 and doc["proposals"][0]["refusal"]["rule"] == "target_unconfigured"


def test_a_live_drafting_row_is_already_running(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = skill(work)
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)  # leaves it drafting, leased
    cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    for extra in ((), ("--again",)):
        code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), *extra)
        assert code == 20 and doc["error"]["details"]["reason"] == "already_running"
    assert len(rows()) == 1


def test_concurrent_calls_create_one_live_row(
    fake: FakeScript, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = skill(work)
    inside = threading.Event()
    release = threading.Event()

    def blocking(prepared: Any) -> None:
        inside.set()
        assert release.wait(30)
        with prepared.db.write() as tx:
            proposals.transition(tx, prepared.row.id, "draft_no_change", lease=prepared.lease)
        leases.release(prepared.db, prepared.lease)

    monkeypatch.setattr(cmd_propose, "model_step", blocking)
    codes: dict[str, int] = {}

    def call(name: str) -> None:
        codes[name] = main(["propose", RETRO, "--candidate", "c1", "--target", str(path)])

    first = threading.Thread(target=call, args=("first",))
    first.start()
    assert inside.wait(30)
    others = [threading.Thread(target=call, args=(f"o{i}",)) for i in range(2)]
    for t in others:
        t.start()
    for t in others:
        t.join(60)
    release.set()
    first.join(60)
    assert codes == {"first": 0, "o0": 20, "o1": 20}
    assert len(rows()) == 1 and slots() == 1


CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from self_improve import gateway
    gateway.home_dir = lambda: sys.argv[1]
    gateway.user_name = lambda: "tester"
    from self_improve.cli import main
    print("ready", flush=True)
    deadline = time.monotonic() + 60
    while not Path(sys.argv[2]).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    print(main(["propose", "ra-abcdefgh", "--candidate", "c1", "--target", sys.argv[3]]),
          flush=True)
    """
)


@pytest.mark.process
def test_concurrent_processes_create_one_row(
    fake: FakeScript, isolated_environment: Path, work: Path, tmp_path: Path
) -> None:
    path = skill(work)
    go = tmp_path / "go"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, str(isolated_environment), str(go), str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )  # fmt: skip
        for _ in range(3)
    ]
    try:
        for p in procs:
            assert p.stdout is not None and p.stdout.readline().strip() == "ready"
        go.write_text("go")
        for p in procs:
            assert p.stdout is not None
            p.stdout.readline()
            p.wait(timeout=120)
    finally:
        for p in procs:
            if p.poll() is None:
                p.wait(timeout=60)  # our own child, by handle
    assert len(rows()) == 1 and slots() == 1


def test_a_context_file_equal_to_a_config_resolved_target_is_a_usage_error(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, _ = two_skills(fake, work)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--context-file", str(a))
    assert code == 2 and doc["error"]["details"]["field"] == "--context-file"
    assert rows() == [] and step.seen == []


def test_a_context_file_equal_to_an_again_reused_target_is_a_usage_error(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--again", "--context-file", str(path))
    assert code == 2 and doc["error"]["details"]["field"] == "--context-file"
    assert len(rows()) == 1


def test_labels_are_merged_into_an_adopted_unresolved_row(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, first, _ = cli(capsys, RETRO, "--candidate", "c1", "--label", "x=1")
    path = skill(work)
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(path),
        "--label", "a=b", "--label", "x=1",
    )  # fmt: skip
    assert code == 0 and doc["proposals"][0]["id"] == first["proposals"][0]["id"]
    labels = doc["proposals"][0]["labels"]
    assert labels[-2:] == ["x=1", "a=b"] and len(labels) == len(set(labels))
    assert len(rows()) == 1
    valid(doc)


def test_labels_over_the_cap_on_an_adopted_row_are_a_usage_error(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = [x for i in range(60) for x in ("--label", f"k{i}=v")]
    cli(capsys, RETRO, "--candidate", "c1", *first)  # 60 of ours and the 4 system labels
    path = skill(work)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--label", "n=1")
    assert code == 2 and doc["error"]["details"]["field"] == "--label"
    assert rows() == [("unresolved",)] and slots() == 0


def test_candidates_are_processed_in_numeric_order_whatever_the_argv_order(
    fake: FakeScript,
    step: Step,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1")
    a, b = two_skills(fake, work)
    set_candidates(fake, candidate("c1", "alpha"), candidate("c3", "beta"))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c3", "--candidate", "c1")
    assert code == 20 and doc["error"]["details"]["reason"] == "daily_limit"
    assert [p["candidate_id"] for p in doc["proposals"]] == ["c1"]
    assert doc["skipped"] == []


def test_candidate_order_is_numeric_not_textual(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    set_candidates(fake, candidate("c2"), candidate("c10"))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c10", "--candidate", "c2")
    assert code == 0
    assert [p["candidate_id"] for p in doc["proposals"]] == ["c2", "c10"]


# --- --dry-run ----------------------------------------------------------------------------------


def state_files() -> dict[str, bytes]:
    root = gateway.state_dir()
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


SIDECARS = ("state.db-wal", "state.db-shm")


def home_tree(*, sidecars: bool = True) -> dict[str, bytes | None]:
    """Every path under the home (directories as ``None``), to compare before and after.

    A read-only open of an existing ``state.db`` may leave transient ``-wal``/``-shm`` sidecars
    (``store.open_store(read_only=True)``, documented there); ``sidecars=False`` leaves those
    two names out. With no state directory at all nothing is excluded.
    """
    root = Path(gateway.home_dir())
    return {
        str(p.relative_to(root)): (None if p.is_dir() else p.read_bytes())
        for p in sorted(root.rglob("*"))
        if sidecars or p.name not in SIDECARS
    }


def test_dry_run_leaves_the_whole_home_tree_unchanged_without_a_state_dir(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mixed(fake, work)
    before = home_tree()
    assert not gateway.state_dir().exists()
    code, doc, _ = cli(capsys, RETRO, "--all", "--dry-run")
    assert code == 0 and doc["candidates"][0]["action"] == "draft"
    assert home_tree() == before
    assert not gateway.state_dir().exists()
    assert [c for c in fake.calls("claude-session") if c["step"] == "start_dry_run"]


def test_dry_run_leaves_the_whole_home_tree_unchanged_with_a_state_dir(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mixed(fake, work)
    cli(capsys, RETRO, "--candidate", "c2")  # a real call: the state dir, store and logs exist
    before = home_tree(sidecars=False)
    assert any(name.endswith("state.db") for name in before)
    code, doc, _ = cli(capsys, RETRO, "--all", "--dry-run")
    assert code == 0 and [c["action"] for c in doc["candidates"]][0] == "draft"
    assert home_tree(sidecars=False) == before


def test_dry_run_writes_nothing_without_a_state_dir(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mixed(fake, work)
    code, doc, _ = cli(capsys, RETRO, "--all", "--dry-run")
    assert code == 0
    assert [c["action"] for c in doc["candidates"]] == ["draft", "unresolved", "refused", "draft"]
    assert not (gateway.state_dir() / "state.db").exists()
    assert step.seen == []


def test_dry_run_prints_the_plan_and_writes_nothing(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = skill(work, "alpha")
    write_config(
        Path(os.environ["HOME"]),
        f'targets:\n  - {{path: "{a}", class: skill, name: alpha}}\n',
    )
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "none"))
    # a store with one earlier row so audit, log and store can be compared
    cli(capsys, RETRO, "--candidate", "c2")
    before = state_files()
    count = len(rows())
    code, doc, _ = cli(capsys, RETRO, "--all", "--dry-run")
    assert code == 0
    assert doc["dry_run"] is True
    actions = {c["candidate_id"]: c for c in doc["candidates"]}
    assert actions["c1"] == {
        "candidate_id": "c1", "target_path": str(a), "tier": "ordinary", "action": "draft",
    }  # fmt: skip
    assert actions["c2"]["action"] == "existing"
    assert doc["launch"] == {
        "skill": "self-improve:improve", "mode": "headless", "sandbox": "required",
        "tools": ["Read", "Write", "Bash", "Skill"],
    }  # fmt: skip
    valid(doc)
    assert len(rows()) == count and slots() == 0 and step.seen == []
    assert any(name.endswith(".jsonl") or name == "state.db" for name in before)
    assert state_files() == before


def test_dry_run_scratch_mkdir_failure_leaves_no_temp_directory(
    fake: FakeScript,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import tempfile

    path = skill(work)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    real_mkdir = os.mkdir

    def failing(target: Any, *args: Any, **kwargs: Any) -> None:
        if str(target).endswith("/tmp") and "self-improve-dry-" in str(target):
            raise OSError("no space")
        real_mkdir(target, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", failing)
    code, _, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--dry-run")
    assert code != 0
    assert not list(tmp_path.glob("self-improve-dry-*"))


def test_dry_run_refused_and_unresolved_actions(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = work / ".env"
    env.write_text("A=1\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(env), "--dry-run")
    assert code == 0
    assert doc["candidates"] == [
        {"candidate_id": "c1", "target_path": str(env), "tier": "refused", "action": "refused"}
    ]
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--dry-run")
    assert doc["candidates"][0]["action"] == "unresolved"
    assert not (gateway.state_dir() / "state.db").exists()


def test_dry_run_of_a_live_row_is_already_running(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = skill(work)
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)
    cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path), "--dry-run")
    assert code == 20 and doc["error"]["details"]["reason"] == "already_running"


def test_dry_run_still_refuses_an_explicit_context_file_for_a_drafting_candidate(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = skill(work)
    notes = work / "notes.txt"
    notes.write_text("x\n")
    code, doc, _ = cli(
        capsys, RETRO, "--candidate", "c1", "--target", str(target),
        "--context-file", str(notes), "--dry-run",
    )  # fmt: skip
    assert code == 20 and doc["error"]["details"]["rule"] == "context_tier"


def test_dry_run_with_again_plans_a_new_draft_and_stores_nothing(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = skill(work)
    cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    before = home_tree(sidecars=False)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--again", "--dry-run")
    assert code == 0
    assert doc["candidates"] == [
        {"candidate_id": "c1", "target_path": str(path), "tier": "ordinary", "action": "draft"}
    ]
    assert home_tree(sidecars=False) == before and len(rows()) == 1 and len(step.seen) == 1


def test_a_denied_draft_tool_is_config_invalid_before_anything(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for extra in ((), ("--dry-run",)):
        write_config(Path(os.environ["HOME"]), "draft:\n  tools: [Read, Write, WebFetch]\n")
        before = home_tree()
        code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", *extra)
        assert code == 2 and doc["error"]["code"] == "config_invalid"
        assert doc["error"]["details"]["field"] == "draft.tools"
        assert doc["proposals"] == [] and home_tree() == before
        assert not gateway.state_dir().exists() and step.seen == []
    assert fake.calls("session-audit") == []


@pytest.mark.parametrize(
    ("argv", "field"),
    [
        ((), "--candidate"),
        (("--candidate", "c1", "--all"), "--candidate"),
        (("--candidate", "c1", "--candidate", "c1"), "--candidate"),
        (("--all", "--target", "/x/SKILL.md"), "--target"),
        (("--candidate", "c1", "--candidate", "c2", "--target", "/x/SKILL.md"), "--target"),
        (
            ("--candidate", "c1", *[x for i in range(5) for x in ("--context-file", f"/a{i}.md")]),
            "--context-file",
        ),
    ],
)
def test_selection_usage_errors_exit_2_before_anything(
    fake: FakeScript, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], field: str
) -> None:
    code, doc, _ = cli(capsys, RETRO, *argv)
    assert code == 2 and doc["error"]["details"]["field"] == field
    assert doc["proposals"] == [] and fake.calls() == [] and rows_absent()


def test_a_superseded_retro_needs_allow_superseded(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("session-audit", "retro_list", retro_listing(retro_row(superseded=True)))
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 20 and doc["error"]["details"]["reason"] == "retro_not_done"
    assert rows() == []
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--allow-superseded")
    assert code == 0 and [p["state"] for p in doc["proposals"]] == ["unresolved"]


# --- flags, versions and retro errors -----------------------------------------------------------


def test_interactive_mode_is_exit_2(fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--mode", "interactive")
    assert code == 2 and doc["error"]["details"]["reason"] == "mode_unsupported"
    assert rows_absent()


def rows_absent() -> bool:
    return not (gateway.state_dir() / "state.db").exists()


def test_a_foreign_skill_is_exit_2(fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--skill", "evil:thing")
    assert code == 2 and doc["error"]["details"]["field"] == "--skill"
    assert rows_absent()


def test_too_many_labels_is_exit_2(fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
    labels = [x for i in range(61) for x in ("--label", f"k{i}=v")]
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", *labels)
    assert code == 2 and doc["error"]["details"]["field"] == "--label"


def test_a_malformed_target_path_is_exit_2_before_anything(
    fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", "/a/../b")
    assert code == 2 and doc["error"]["details"]["field"] == "--target"
    assert fake.calls() == [] and rows_absent()


def test_old_session_audit_stops_the_whole_call(
    fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("session-audit", "version", {"raw": "session-audit 0.29.0\n"})
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code == 12 and doc["error"]["details"]["reason"] == "session_audit_too_old"
    assert doc["proposals"] == [] and rows_absent() is False and rows() == []


def test_retro_that_is_not_done_stores_nothing(
    fake: FakeScript, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.script("session-audit", "retro_show", {"doc": {"state": "running"}})
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 20 and doc["error"]["details"]["reason"] == "retro_not_done"
    assert rows() == []


def test_unknown_retro_is_exit_10(fake: FakeScript, capsys: pytest.CaptureFixture[str]) -> None:
    fake.retros("ra-zzzzzzzz")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--again")
    assert code == 10 and rows() == []


# --- hostile text -------------------------------------------------------------------------------


def test_hostile_candidate_text_is_never_echoed_or_used_as_a_path(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = work / "pwned"
    hint = f"../../etc/passwd {{0}} \x1b]0;pwn\x07 $(touch {marker}) ~/.ssh/id_rsa"
    set_candidates(fake, candidate("c1", hint))

    def clean(text: str) -> None:
        assert "\x1b" not in text and "pwn" not in text.replace("pwned", "")
        assert "passwd" not in text and "id_rsa" not in text and "touch" not in text

    code, doc, err = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 0 and doc["proposals"][0]["state"] == "unresolved"
    clean(err)  # the JSON proposal carries the candidate snapshot by design
    for argv in (("--again",), ("--again", "--dry-run"), ()):
        capsys.readouterr()
        out = main(["propose", RETRO, "--candidate", "c1", *argv])
        text = capsys.readouterr()
        assert out == 0
        clean(text.out + text.err)
    assert not marker.exists()


def test_human_output_lists_ids_and_states(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["propose", RETRO, "--candidate", "c1"]) == 0
    assert capsys.readouterr().out.split()[1:] == ["c1", "unresolved"]


# --- signals and the retro boundary -------------------------------------------------------------


def test_a_signal_during_the_hand_off_fails_the_row_as_interrupted(
    fake: FakeScript, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = skill(work)

    def interrupted(_prepared: Any) -> None:
        raise sigexit.SignalExit(130)

    monkeypatch.setattr(cmd_propose, "model_step", interrupted)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 130
    assert rows("state, reason") == [("failed", "interrupted")]
    with store.open_store() as db:
        assert db.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 0
    assert slots() == 1


def test_no_other_command_reads_the_retro_after_the_row_exists(
    fake: FakeScript, step: Step, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1")
    assert code == 0
    seen = len(fake.calls("session-audit"))
    assert seen >= 2
    pid = doc["proposals"][0]["id"]
    assert main(["reject", pid]) == 0
    assert len(fake.calls("session-audit")) == seen


def test_the_result_object_of_every_error_validates(
    fake: FakeScript, step: Step, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = work / ".env"
    env.write_text("A=1\n")
    target = skill(work)
    bad = work / "notes.txt"
    bad.write_text("x\n")
    cases = [
        (2, (RETRO, "--candidate", "c1", "--target", "/a/../b")),
        (2, (RETRO,)),
        (10, (RETRO, "--candidate", "c9")),
        (20, (RETRO, "--candidate", "c1", "--target", str(env))),
        (20, (RETRO, "--candidate", "c1", "--target", str(target), "--context-file", str(bad))),
        (22, None),
    ]
    for code_wanted, argv in cases:
        if argv is None:
            set_candidates(fake)
            argv = (RETRO, "--all")
        code, doc, _ = cli(capsys, *argv)
        assert code == code_wanted, argv
        valid(doc)
        assert doc["error"]["code"] in ("usage", "not_found", "refused", "nothing_to_do")
    fake.script("claude-session", "start_dry_run", {"exit": 12})
    set_candidates(fake, candidate("c1", "alpha"), candidate("c2", "alpha"))
    write_config(
        Path(os.environ["HOME"]),
        f'targets:\n  - {{path: "{target}", class: skill, name: alpha}}\n',
    )
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c2")
    assert code == 12
    valid(doc)


def lease_count() -> int:
    with store.open_store() as db:
        return db.conn.execute("SELECT count(*) FROM leases").fetchone()[0]


def test_a_signal_in_the_log_write_after_the_commit_fails_the_row_as_interrupted(
    fake: FakeScript, step: Step, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = skill(work)

    def signalled(_call: Any, _row: Any) -> None:
        raise sigexit.SignalExit(143)

    monkeypatch.setattr(cmd_propose, "_log", signalled)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 143
    assert rows("state, reason") == [("failed", "interrupted")]
    assert lease_count() == 0 and slots() == 1 and step.seen == []


def test_a_keyboard_interrupt_fails_the_row_as_interrupted(
    fake: FakeScript, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = skill(work)

    def interrupted(_prepared: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cmd_propose, "model_step", interrupted)
    assert main(["propose", RETRO, "--candidate", "c1", "--target", str(path)]) == 130
    assert rows("state, reason") == [("failed", "interrupted")] and lease_count() == 0


def test_an_unexpected_exception_in_the_model_step_fails_that_row_only(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    two_skills(fake, work)
    good = Step()

    def sometimes(prepared: Any) -> None:
        if prepared.row.data["candidate_id"] == "c2":
            raise RuntimeError("boom")
        good(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", sometimes)
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert code != 0 and doc["error"]["code"] == "internal"
    assert "boom" not in json.dumps(doc["error"])
    assert [(p["candidate_id"], p["state"]) for p in doc["proposals"]] == [
        ("c1", "no_change"),
        ("c2", "failed"),
    ]
    assert doc["proposals"][1]["reason"] == "session_not_started"
    assert lease_count() == 0 and slots() == 2
    valid(doc)


def test_an_unexpected_exception_does_not_lose_the_rows_of_earlier_candidates(
    fake: FakeScript,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    two_skills(fake, work)
    good = Step()

    def first_fails(prepared: Any) -> None:
        if prepared.row.data["candidate_id"] == "c1":
            raise RuntimeError("boom")
        good(prepared)

    monkeypatch.setattr(cmd_propose, "model_step", first_fails)
    code, doc, _ = cli(capsys, RETRO, "--all")
    assert [(p["candidate_id"], p["state"]) for p in doc["proposals"]] == [
        ("c1", "failed"),
        ("c2", "no_change"),
    ]
    assert doc["error"]["code"] == "internal"


# --- concurrency, with a barrier after the pre-check lookup -------------------------------------


def barrier_after_lookup(monkeypatch: pytest.MonkeyPatch, parties: int) -> None:
    """Both callers finish the lookup of step 5 before either enters the transaction of step 10."""
    gate = threading.Barrier(parties, timeout=30)
    real = proposals.lookup

    def lookup(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        gate.wait()
        return found

    monkeypatch.setattr(proposals, "lookup", lookup)


def run_threads(argvs: list[list[str]]) -> list[int]:
    codes: list[int] = [-1] * len(argvs)

    def call(i: int) -> None:
        codes[i] = main(argvs[i])

    threads = [threading.Thread(target=call, args=(i,)) for i in range(len(argvs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    return codes


def test_two_calls_past_the_lookup_still_create_one_row(
    fake: FakeScript, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = skill(work)
    store.open_store().close()  # the store exists: this test is about the transaction
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)  # the row stays drafting
    barrier_after_lookup(monkeypatch, 2)
    argv = ["propose", RETRO, "--candidate", "c1", "--target", str(path), "--json"]
    codes = run_threads([argv, argv])
    assert sorted(codes) == [0, 20]
    assert len(rows()) == 1 and slots() == 1


def test_two_candidates_past_the_lookup_spend_one_slot(
    fake: FakeScript, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_skills(fake, work)
    monkeypatch.setenv("SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY", "1")
    store.open_store().close()
    monkeypatch.setattr(cmd_propose, "model_step", lambda p: None)
    barrier_after_lookup(monkeypatch, 2)
    codes = run_threads([["propose", RETRO, "--candidate", c, "--json"] for c in ("c1", "c2")])
    assert sorted(codes) == [0, 20]
    assert len(rows()) == 1 and slots() == 1


# --- staging through the hand-off (issue #25) -----------------------------------------------------


def staging_step(box: dict[str, Any]) -> Any:
    """A model step that stages the run from ``prepared`` like #26 will, then finishes the row."""
    from self_improve import staging

    inner = Step()

    def run(prepared: Any) -> None:
        staged = staging.stage_prepared(prepared)
        try:
            box["staged"] = staged
            box["files"] = sorted(p.name for p in Path(staged.inputs_dir).iterdir())
            box["request"] = json.loads((Path(staged.inputs_dir) / "request.json").read_text())
            box["target"] = (Path(staged.inputs_dir) / staged.target.name).read_bytes()
            box["row"] = prepared.row
            inner(prepared)
        finally:
            staged.cleanup()

    return run


def test_the_hand_off_stages_the_exact_bytes_and_cleans_up(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box: dict[str, Any] = {}
    monkeypatch.setattr(cmd_propose, "model_step", staging_step(box))
    path = skill(work, text="# Demo\nBody.\n")
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 0
    assert box["files"] == ["request.json", "target.md"]
    assert box["target"] == b"# Demo\nBody.\n"
    request = box["request"]
    assert request["proposal_id"] == doc["proposals"][0]["id"]
    assert request["target_sha256"] == hashlib.sha256(b"# Demo\nBody.\n").hexdigest()
    assert schemacheck.errors(request, "slot/request.json") == []
    staged = box["staged"]
    assert not Path(staged.inputs_dir).exists() and staged.prompt_path is None


def test_context_warnings_are_stored_on_the_row_and_shown(
    fake: FakeScript,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box: dict[str, Any] = {}
    monkeypatch.setattr(cmd_propose, "model_step", staging_step(box))
    path = skill(work, text="# Demo\nBody.\n")
    refs = path.parent / "references"
    refs.mkdir()
    for name in ("a.md", "b.md", "c.md", "d.md", "e.md"):
        (refs / name).write_text(f"ref {name}\n")
    (refs / "z.md").write_text(SECRET)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    assert code == 0
    assert box["files"] == [
        "context-1.md", "context-2.md", "context-3.md", "context-4.md", "request.json", "target.md",
    ]  # fmt: skip
    assert rows("context_warnings") == [('["context_truncated"]',)]
    shown = main(["show", doc["proposals"][0]["id"], "--json"])
    out = json.loads(capsys.readouterr().out)
    assert shown == 0 and out["warnings"] == ["context_truncated"]
