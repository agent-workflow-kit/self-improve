# ruff: noqa: F811, F401
"""Artifact validation (issue #27): the steps of docs/interface.md, Artifact validation, in order.

The session layer is the fake claude-session of the other drafting tests; the frozen artifact is
a real file the test writes under its own directory, with the run's real token and hashes, and
the real ``artifact.artifact_step`` reads it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from self_improve import artifact, csdocs, parse, plan, proposals, session, store
from self_improve.cli import main

from .fakes import FakeScript
from .test_propose import (  # noqa: F401  (fixtures)
    RETRO,
    candidate,
    cli,
    fake,
    modes,
    set_candidates,
    skill,
    slots,
    work,
    write_config,
)
from .test_session import ID, Spy, lease_count, row, spy, steps  # noqa: F401

REPO = Path(__file__).resolve().parent.parent
MARKER = (REPO / "plugin/skills/improve/references/marker.txt").read_text().rstrip("\n")
TEXT = "# Demo\nBody.\n"
MANY = "".join(f"line{i:03d}\n" for i in range(30))
GOOD_PAIRS = [{"old": "Body.", "new": "Better body."}]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def good(staged: Any, **change: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "proposal_id": staged.proposal_id,
        "run_token": staged.run_token,
        "target_sha256": staged.target.sha256,
        "marker": MARKER,
        "outcome": "edit",
        "rationale": "The body is vague.",
        "replacements": GOOD_PAIRS,
    }
    doc.update(change)
    return {k: v for k, v in doc.items() if v is not ...}


class Step:
    """Replaces ``session.artifact_step``: writes the frozen file, then runs the real step.

    ``make(staged)`` returns the document (a dict, dumped as JSON) or raw bytes. ``report`` edits
    the ``csdocs.Artifact`` the session would have reported (name, size, sha, path).
    """

    def __init__(
        self,
        directory: Path,
        make: Callable[[Any], Any] = good,
        report: Callable[[csdocs.Artifact, bytes], csdocs.Artifact] | None = None,
        write: Callable[[Path, bytes], None] | None = None,
        before: Callable[[Any], object] | None = None,
    ) -> None:
        self.directory = directory
        self.make = make
        self.report = report
        self.write = write
        self.before = before
        self.collected: list[session.Collected] = []

    def __call__(self, prepared: Any, staged: Any, collected: session.Collected) -> None:
        made = self.make(staged)
        data = made if isinstance(made, bytes) else json.dumps(made).encode()
        path = self.directory / "proposal.json"
        if self.write is not None:
            self.write(path, data)
        else:
            path.write_bytes(data)
        frozen = csdocs.Artifact("proposal.json", str(path), sha(data), len(data))
        if self.report is not None:
            frozen = self.report(frozen, data)
        if self.before is not None:
            self.before(prepared)
        self.collected.append(collected)
        artifact.artifact_step(prepared, staged, dataclasses.replace(collected, artifact=frozen))


@pytest.fixture
def frozen(tmp_path: Path) -> Path:
    path = tmp_path / "frozen"
    path.mkdir()
    return path


def install(monkeypatch: pytest.MonkeyPatch, step: Step) -> Step:
    monkeypatch.setattr(session, "artifact_step", step)
    return step


def draft(
    capsys: pytest.CaptureFixture[str], work: Path, text: str = TEXT, name: str = "demo"
) -> tuple[int, Any, Path]:
    path = skill(work, name, text)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    return code, doc, path


def stored(columns: str) -> tuple[Any, ...]:
    return row(columns)


def failed_with(code: int, doc: Any, reason: str, rule: str | None = None) -> None:
    assert code == 12, doc
    details = doc["error"]["details"]
    assert details["reason"] == reason
    if rule is not None:
        assert details["rule"] == rule
    p = doc["proposals"][0]
    assert p["state"] == "failed" and p["reason"] == reason
    assert lease_count() == 0 and slots() == 1


# --- success ----------------------------------------------------------------------------------


def test_an_edit_is_stored_as_ready_with_its_hashes_and_plan(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen))
    code, doc, path = draft(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    post = TEXT.replace("Body.", "Better body.").encode()
    (
        state, outcome, rationale, replacements, pre, post_sha, plan_sha, size, revision, cost,
    ) = stored(
        "state, outcome, rationale, replacements, pre_sha256, post_sha256, plan_sha256,"
        " target_size, revision, cost_usd"
    )  # fmt: skip
    assert (state, outcome, rationale) == ("ready", "edit", "The body is vague.")
    assert json.loads(replacements) == GOOD_PAIRS
    assert (pre, post_sha, size, revision, cost) == (sha(TEXT.encode()), sha(post), 13, 1, 0.01)
    expected = plan.Plan(
        action="accept",
        proposal_id=doc["proposals"][0]["id"],
        revision=1,
        path=str(path),
        tier="ordinary",
        pre_sha256=sha(TEXT.encode()),
        size=13,
        edit_sha256=plan.edit_sha256([("Body.", "Better body.")]),
        post_sha256=sha(post),
    )
    assert plan_sha == expected.sha256()
    assert lease_count() == 0 and "forget" not in steps(fake)  # a ready proposal keeps its session


def test_the_stored_plan_is_the_one_accept_computes(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, isolated_environment: Path,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen))
    code, doc, _ = draft(capsys, work)
    assert code == 0
    pid = doc["proposals"][0]["id"]
    capsys.readouterr()
    main(["--json", "accept", "--dry-run", pid])
    out = json.loads(capsys.readouterr().out)
    assert out["plan_sha256"] == stored("plan_sha256")[0]


def test_no_change_is_stored_with_its_rationale_and_keeps_the_session(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, lambda s: good(s, outcome="no_change", replacements=[])))
    code, doc, _ = draft(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "no_change"
    assert stored("outcome, rationale, replacements, plan_sha256") == (
        "no_change", "The body is vague.", "[]", None)  # fmt: skip
    assert "forget" not in steps(fake) and lease_count() == 0


def test_the_stored_copy_is_what_the_artifact_said_not_the_frozen_file(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    step = install(monkeypatch, Step(frozen))
    code, _doc, _ = draft(capsys, work)
    assert code == 0
    (frozen / "proposal.json").write_bytes(b"{}")  # a later change of the frozen file is moot
    assert json.loads(stored("replacements")[0]) == GOOD_PAIRS
    assert step.collected[0].implicit is False


# --- step 1: no artifact ----------------------------------------------------------------------


def test_a_missing_artifact_is_no_artifact(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    fake.script(
        "claude-session",
        "status",
        {"doc": {"run": {"report": {"implicit": False, "artifact": None}}}},
    )
    fake.script("claude-session", "exec", {"doc": {"report": {"artifact": None}}})
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "no_artifact")
    assert steps(fake)[-1] == "forget"


def test_implicit_wins_over_a_present_artifact(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = {"name": "result.md"}
    fake.script(
        "claude-session",
        "status",
        {"doc": {"run": {"report": {"implicit": True, "summary": None, "artifact": result}}}},
    )
    fake.script("claude-session", "exec", {"doc": {"report": {"artifact": result}}})
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "no_artifact")


# --- steps 2 and 3: the frozen file ------------------------------------------------------------


def reported(**change: Any) -> Callable[[csdocs.Artifact, bytes], csdocs.Artifact]:
    return lambda a, _data: dataclasses.replace(a, **change)


def link_instead(path: Path, data: bytes) -> None:
    real = path.parent / "real.json"
    real.write_bytes(data)
    path.symlink_to(real)


def fifo_instead(path: Path, _data: bytes) -> None:
    os.mkfifo(path)


FILE_CASES: dict[str, dict[str, Any]] = {
    "wrong_name": {"report": reported(name="other.json")},
    "reported_size_over_limit": {"report": reported(size=65537)},
    "file_longer_than_reported": {"report": lambda a, d: dataclasses.replace(a, size=len(d) - 1)},
    "file_shorter_than_reported": {"report": lambda a, d: dataclasses.replace(a, size=len(d) + 1)},
    "hash_differs": {"report": reported(sha256="1" * 64)},
    "symlink": {"write": link_instead},
    "fifo": {"write": fifo_instead},
    "missing": {"report": reported(path="/nonexistent/proposal.json")},
    "directory": {"report": lambda a, d: dataclasses.replace(a, path=str(Path(a.path).parent))},
}


@pytest.mark.parametrize("case", sorted(FILE_CASES))
def test_a_bad_frozen_file_is_artifact_invalid_before_any_parsing(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:  # fmt: skip
    def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("parsed")

    parsed: list[int] = []
    real = parse.load_strict_json
    monkeypatch.setattr(
        parse, "load_strict_json", lambda *a, **k: (parsed.append(1), real(*a, **k))
    )
    install(monkeypatch, Step(frozen, **FILE_CASES[case]))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "artifact_invalid")
    assert parsed == []


def test_an_oversize_file_is_refused_even_when_the_report_lies_about_its_size(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    big = b" " * 70_000
    install(monkeypatch, Step(frozen, lambda _s: big, report=reported(size=10, sha256=sha(big))))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "artifact_invalid")


def test_a_file_of_exactly_the_limit_is_read_and_then_fails_as_json_not_as_size(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seen: list[bytes] = []
    real = artifact.parse_document
    monkeypatch.setattr(artifact, "parse_document", lambda raw: (seen.append(raw), real(raw))[1])
    install(monkeypatch, Step(frozen, lambda _s: b" " * 65_536))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "artifact_invalid")
    assert len(seen) == 1 and len(seen[0]) == 65_536


# --- step 4: strict JSON and the closed schema --------------------------------------------------


def raw(text: str) -> Callable[[Any], bytes]:
    return lambda _s: text.encode()


def nested(depth: int) -> Callable[[Any], dict[str, Any]]:
    def make(s: Any) -> dict[str, Any]:
        value: Any = "x"
        for _ in range(depth):
            value = [value]
        return good(s, rationale=value)

    return make


SCHEMA_CASES: dict[str, Callable[[Any], Any]] = {
    "empty": lambda _s: b"",
    "not_utf8": lambda _s: b"\xff\xfe{}",
    "bom": lambda s: b"\xef\xbb\xbf" + json.dumps(good(s)).encode(),
    "not_json": raw("nope"),
    "array": raw("[]"),
    "string": raw('"x"'),
    "null": raw("null"),
    "trailing_text": lambda s: json.dumps(good(s)).encode() + b" x",
    "duplicate_key": lambda s: json.dumps(good(s))[:-1].encode() + b', "outcome": "edit"}',
    "nan": lambda s: json.dumps(good(s, rationale=...)).encode()[:-1] + b', "rationale": NaN}',
    "infinity": lambda s: (
        json.dumps(good(s, rationale=...)).encode()[:-1] + b', "rationale": Infinity}'
    ),
    "negative_infinity": lambda s: (
        json.dumps(good(s, rationale=...)).encode()[:-1] + b', "rationale": -Infinity}'
    ),
    "depth_over_8": nested(8),
    "overflowing_float": lambda s: (
        json.dumps(good(s, rationale=...)).encode()[:-1] + b', "rationale": 1e999}'
    ),
    "digit_limit_integer": lambda s: (
        json.dumps(good(s, rationale=...)).encode()[:-1] + b', "rationale": ' + b"9" * 5000 + b"}"
    ),
    "extra_key": lambda s: good(s, extra="x"),
    "path_key": lambda s: good(s, target_path="/etc/passwd"),
    "path_like_key": lambda s: good(s, **{"../x": "y"}),
    "missing_proposal_id": lambda s: good(s, proposal_id=...),
    "missing_marker": lambda s: good(s, marker=...),
    "missing_replacements": lambda s: good(s, replacements=...),
    "proposal_id_wrong_shape": lambda s: good(s, proposal_id="SP-AAAAAAAA"),
    "run_token_short": lambda s: good(s, run_token="short"),
    "run_token_bad_chars": lambda s: good(s, run_token="a" * 15 + "/"),
    "target_sha_uppercase": lambda s: good(s, target_sha256=s.target.sha256.upper()),
    "target_sha_short": lambda s: good(s, target_sha256="a" * 63),
    "proposal_id_number": lambda s: good(s, proposal_id=7),
    "marker_empty": lambda s: good(s, marker=""),
    "marker_over_256": lambda s: good(s, marker="m" * 257),
    "outcome_unknown": lambda s: good(s, outcome="delete"),
    "outcome_not_string": lambda s: good(s, outcome=["edit"]),
    "rationale_empty": lambda s: good(s, rationale=""),
    "rationale_over_1000": lambda s: good(s, rationale="r" * 1001),
    "rationale_not_string": lambda s: good(s, rationale=5),
    "replacements_not_list": lambda s: good(s, replacements={"old": "a", "new": "b"}),
    "replacements_empty_for_edit": lambda s: good(s, replacements=[]),
    "replacements_for_no_change": lambda s: good(s, outcome="no_change"),
    "replacements_over_100": lambda s: good(
        s, replacements=[{"old": f"o{i}", "new": f"n{i}"} for i in range(101)]
    ),
    "pair_not_object": lambda s: good(s, replacements=["x"]),
    "pair_extra_key": lambda s: good(s, replacements=[{"old": "a", "new": "b", "path": "/x"}]),
    "pair_missing_new": lambda s: good(s, replacements=[{"old": "a"}]),
    "pair_new_null": lambda s: good(s, replacements=[{"old": "a", "new": None}]),
    "pair_old_number": lambda s: good(s, replacements=[{"old": 1, "new": "b"}]),
}


def _surrogate(s: Any) -> bytes:
    return json.dumps(good(s)).encode().replace(b"The body is vague.", b"vague \\ud800 body")


SCHEMA_CASES["rationale_lone_surrogate"] = _surrogate
SCHEMA_CASES["pair_lone_surrogate"] = lambda s: (
    json.dumps(good(s)).encode().replace(b"Better body.", b"\\udc00")
)


@pytest.mark.parametrize("case", sorted(SCHEMA_CASES))
def test_a_negative_corpus_case_is_artifact_invalid(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, SCHEMA_CASES[case]))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "artifact_invalid")


def test_depth_eight_passes_and_nine_fails() -> None:
    ok = json.dumps(
        {
            "proposal_id": "sp-aaaaaaaa", "run_token": "t" * 16, "target_sha256": "a" * 64,
            "marker": "m", "outcome": "edit", "rationale": "r",
            "replacements": [{"old": "a", "new": "b"}],
        }
    ).encode()  # fmt: skip
    assert artifact.parse_document(ok).outcome == "edit"
    with pytest.raises(artifact.Failure):
        artifact.parse_document(b'{"a":' + b"[" * 8 + b"]" * 8 + b"}")


def test_the_closed_schema_has_no_path_key_and_the_tool_has_none() -> None:
    schema = json.loads((REPO / "schemas/slot/artifact.json").read_text())
    assert set(schema["properties"]) == set(artifact.KEYS)
    assert schema["additionalProperties"] is False
    assert not any("path" in key for key in schema["properties"])
    assert not any("path" in key for key in artifact.KEYS)


def test_an_unexpected_exception_is_artifact_invalid_not_exit_1(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    def boom(_raw: bytes) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(artifact, "parse_document", boom)
    install(monkeypatch, Step(frozen))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "artifact_invalid")


# --- steps 5 and 6: identity and marker --------------------------------------------------------


IDENTITY_CASES: dict[str, Callable[[Any], Any]] = {
    "other_proposal": lambda s: good(s, proposal_id="sp-bbbbbbbb"),
    "replayed_token": lambda s: good(s, run_token="OLD" + "x" * 29),
    "other_target_hash": lambda s: good(s, target_sha256="0" * 64),
}


@pytest.mark.parametrize("case", sorted(IDENTITY_CASES))
def test_an_echo_that_is_not_this_runs_is_identity_mismatch(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, IDENTITY_CASES[case]))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "identity_mismatch")


def test_an_artifact_of_an_earlier_run_fails_identity_mismatch(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    old: dict[str, Any] = {}

    def make(s: Any) -> dict[str, Any]:
        doc = good(s)
        if old:
            doc["run_token"] = old["token"]  # the second draft replays the first one's token
        old.setdefault("token", s.run_token)
        return doc

    install(monkeypatch, Step(frozen, make))
    code, doc, _ = draft(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"
    set_candidates(fake, candidate("c2"))
    path = skill(work, "other", TEXT)
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c2", "--target", str(path))
    assert code == 12 and doc["error"]["details"]["reason"] == "identity_mismatch"


def test_the_marker_must_be_the_skills_line(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, lambda s: good(s, marker=MARKER + "x")))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "marker_mismatch")


def test_a_marker_with_a_trailing_newline_is_not_the_line(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, lambda s: good(s, marker=MARKER + "\n")))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "marker_mismatch")


def test_identity_is_checked_before_the_marker(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, lambda s: good(s, marker="bad", proposal_id="sp-bbbbbbbb")))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "identity_mismatch")


def test_a_configured_skill_uses_its_configured_marker() -> None:
    from self_improve import config

    class Cfg:
        def get(self, key: str) -> Any:
            return "custom-marker"

    assert artifact.expected_marker(Cfg(), "acme:rewrite") == "custom-marker"  # type: ignore[arg-type]
    assert artifact.expected_marker(Cfg(), config.DEFAULT_SKILL) == MARKER  # type: ignore[arg-type]


# --- step 7: the edit rules --------------------------------------------------------------------


def pairs(*items: tuple[str, str]) -> Callable[[Any], dict[str, Any]]:
    return lambda s: good(s, replacements=[{"old": o, "new": n} for o, n in items])


RULE_CASES: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "old_not_found": (TEXT, pairs(("zzz", "b"))),
    "old_not_found_empty_old": (TEXT, pairs(("", "b"))),
    "old_not_unique": (TEXT, pairs(("o", "b"))),
    "old_not_unique_same_old_twice": (TEXT, pairs(("Body.", "a"), ("Body.", "b"))),
    "old_equals_new": (TEXT, pairs(("Body.", "Body."))),
    "overlap": ("abcd\n", pairs(("abc", "x"), ("bcd", "y"))),
    "too_many_pairs": (MANY, pairs(*[(f"line{i:03d}", f"L{i:03d}") for i in range(21)])),
    "refused_char": (TEXT, pairs(("Body.", "x​"))),
    "line_ending": (TEXT, pairs(("Body.", "a\r\nb"))),
    "ratio": (MANY, pairs(*[(f"line{i:03d}\n", "") for i in range(10)])),
    "diff_too_long": (MANY, pairs(("line001", "x\n" * 700))),  # (a) the pair and line precheck
    "diff_too_long_hunk_line": (TEXT, pairs(("Body.", "x" * 2001))),  # (c) 2001 + LF bytes
    "contains_secret": (TEXT, pairs(("Body.", "key AKIAIOSFODNN7EXAMPLE here"))),
    "frontmatter_key": (TEXT, pairs(("Body.", "Body.\n---"))),
    "exec_or_import_line": (TEXT, pairs(("Body.", "Body.\n!ls"))),
    "exec_or_import_line_at": (TEXT, pairs(("Body.", "see @AGENTS.md now"))),
}


@pytest.mark.parametrize("case", sorted(RULE_CASES))
def test_every_edit_rule_gives_invalid_edit_with_its_rule(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:  # fmt: skip
    text, make = RULE_CASES[case]
    install(monkeypatch, Step(frozen, make))
    code, doc, _ = draft(capsys, work, text)
    rule = {
        "old_not_found_empty_old": "old_not_found",
        "old_not_unique_same_old_twice": "old_not_unique",
        "exec_or_import_line_at": "exec_or_import_line",
        "diff_too_long_hunk_line": "diff_too_long",
    }.get(case, case)
    failed_with(code, doc, "invalid_edit", rule)
    assert doc["error"]["details"]["retryable"] is False


def test_a_masked_environment_value_in_new_text_is_contains_secret(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setenv("API_TOKEN", "hunter2hunter2")
    install(monkeypatch, Step(frozen, pairs(("Body.", "pw hunter2hunter2"))))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "contains_secret")


def test_a_json_edit_that_no_longer_parses_is_the_parse_rule(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, pairs(("1", ","))))
    path = work / "skills" / "x" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"a": 1}\n')
    code, doc, _ = cli(capsys, RETRO, "--candidate", "c1", "--target", str(path))
    failed_with(code, doc, "invalid_edit", "parse")


def test_new_text_over_the_configured_cap_is_too_large(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, isolated_environment: Path,
) -> None:  # fmt: skip
    write_config(isolated_environment, "limits:\n  new_text_max_bytes: 10\n")
    install(monkeypatch, Step(frozen, pairs(("Body.", "x" * 11))))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "too_large")


def test_the_diff_length_limit_comes_from_the_config(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, isolated_environment: Path,
) -> None:  # fmt: skip
    write_config(isolated_environment, "display:\n  max_lines: 3\n")
    install(monkeypatch, Step(frozen))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "diff_too_long")


def test_a_rendered_diff_over_the_limit_is_diff_too_long_not_the_precheck(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, isolated_environment: Path,
) -> None:  # fmt: skip
    """(b): the pairs pass the precheck (1 line each, max_lines 4) but the rendered diff is long."""
    write_config(isolated_environment, "display:\n  max_lines: 4\n")
    seen: list[str] = []
    real = artifact.edit.apply_pairs

    def spy_apply(*args: Any, **kwargs: Any) -> Any:
        try:
            return real(*args, **kwargs)
        except artifact.edit.InvalidEdit as exc:
            seen.append(exc.detail)
            raise

    monkeypatch.setattr(artifact.edit, "apply_pairs", spy_apply)
    install(monkeypatch, Step(frozen, pairs(("line001", "A"), ("line020", "B"))))
    code, doc, _ = draft(capsys, work, MANY)
    failed_with(code, doc, "invalid_edit", "diff_too_long")
    assert seen == ["the rendered diff is over 4 lines"]


def test_a_final_newline_failure_is_invalid_edit_with_its_rule(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The rule is unreachable through real pairs (tests/test_edit.py covers the helper); the
    step must still map it."""

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise artifact.edit.InvalidEdit("final_newline", "x")

    monkeypatch.setattr(artifact.edit, "apply_pairs", refuse)
    install(monkeypatch, Step(frozen))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "final_newline")


def test_the_pair_count_cap_comes_from_the_config(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, isolated_environment: Path,
) -> None:  # fmt: skip
    write_config(isolated_environment, "limits:\n  max_pairs: 1\n")
    install(monkeypatch, Step(frozen, pairs(("line001", "A"), ("line002", "B"))))
    code, doc, _ = draft(capsys, work, MANY)
    failed_with(code, doc, "invalid_edit", "too_many_pairs")


def test_the_parse_budget_of_the_command_is_the_one_the_edit_engine_gets(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from self_improve import edit

    budgets: list[Any] = []
    real = edit.apply_pairs

    def spy_apply(*a: Any, **k: Any) -> Any:
        budgets.append(k["budget"])
        return real(*a, **k)

    monkeypatch.setattr(edit, "apply_pairs", spy_apply)
    seen: list[Any] = []

    class Wrap(Step):
        def __call__(self, prepared: Any, staged: Any, collected: Any) -> None:
            seen.append(prepared.budget)
            super().__call__(prepared, staged, collected)

    install(monkeypatch, Wrap(frozen))
    code, _doc, _ = draft(capsys, work)
    assert code == 0 and budgets == seen and budgets[0] is not None


def test_the_edit_is_checked_against_the_staged_bytes_not_a_reread(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    # the target changes on disk before the step: the edit still applies to the staged bytes, and
    # step 8 then reports the change as stale (not as a bad edit)
    target: list[Path] = []
    install(
        monkeypatch,
        Step(frozen, before=lambda p: Path(p.resolved.path).write_text("# Demo\nBody. More\n")),
    )
    code, doc, path = draft(capsys, work)
    target.append(path)
    assert code == 20 and doc["error"]["details"]["reason"] == "stale"


# --- step 8: stale -----------------------------------------------------------------------------


def stale_ok(code: int, doc: Any) -> None:
    assert code == 20, doc
    assert doc["error"]["details"]["reason"] == "stale"
    assert doc["proposals"][0]["state"] == "stale" and doc["proposals"][0]["reason"] is None
    assert lease_count() == 0 and slots() == 1


def test_a_target_changed_during_the_run_is_stale_not_failed(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(
        monkeypatch, Step(frozen, before=lambda p: Path(p.resolved.path).write_text(TEXT + "x\n"))
    )
    code, doc, _ = draft(capsys, work)
    stale_ok(code, doc)
    assert steps(fake)[-1] == "forget"


def test_a_target_changed_during_a_no_change_run_is_stale_too(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(
        monkeypatch,
        Step(
            frozen,
            lambda s: good(s, outcome="no_change", replacements=[]),
            before=lambda p: Path(p.resolved.path).write_text(TEXT + "x\n"),
        ),
    )
    code, doc, _ = draft(capsys, work)
    stale_ok(code, doc)


def test_a_target_deleted_or_replaced_by_a_link_is_stale(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    def swap(p: Any) -> None:
        path = Path(p.resolved.path)
        other = path.parent / "other.md"
        other.write_text(TEXT)
        path.unlink()
        path.symlink_to(other)

    install(monkeypatch, Step(frozen, before=swap))
    code, doc, _ = draft(capsys, work)
    stale_ok(code, doc)


def test_the_target_is_checked_after_the_edit_rules(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(
        monkeypatch,
        Step(frozen, pairs(("zzz", "b")), before=lambda p: Path(p.resolved.path).write_text("x\n")),
    )
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "old_not_found")


def test_a_target_rewritten_with_the_same_bytes_is_not_stale(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, before=lambda p: Path(p.resolved.path).write_text(TEXT)))
    code, doc, _ = draft(capsys, work)
    assert code == 0 and doc["proposals"][0]["state"] == "ready"


# --- no model text leaks -----------------------------------------------------------------------


def test_a_failure_never_echoes_model_text(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    hostile = "ZZ-HOSTILE-`id`-$(x)"
    install(monkeypatch, Step(frozen, pairs((hostile, hostile + "2"))))
    code, doc, err = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "old_not_found")
    assert hostile not in json.dumps(doc)
    with store.open_store() as db:
        text = json.dumps(db.conn.execute("SELECT * FROM proposals").fetchall(), default=str)
    assert hostile not in text


# --- through the whole session path --------------------------------------------------------------


def test_the_real_step_reads_the_file_the_status_reports(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str], spy: Spy,
    tmp_path: Path, isolated_environment: Path,
) -> None:  # fmt: skip
    """No stand-in step: a hook before the exec writes the artifact from the staged request, and
    the scripted status and outcome report that file."""
    out = tmp_path / "frozen-e2e"
    out.mkdir()

    def write_artifact() -> None:
        base = Path(os.environ["XDG_STATE_HOME"]) / "self-improve" / "inputs"
        (request,) = base.glob("*/1/request.json")
        req = json.loads(request.read_bytes())
        doc = {
            "proposal_id": req["proposal_id"],
            "run_token": req["run_token"],
            "target_sha256": req["target_sha256"],
            "marker": MARKER,
            "outcome": "edit",
            "rationale": "Clearer.",
            "replacements": GOOD_PAIRS,
        }
        data = json.dumps(doc).encode()
        (out / "proposal.json").write_bytes(data)
        frozen_doc = {
            "name": "proposal.json", "path": str(out / "proposal.json"),
            "sha256": sha(data), "size": len(data),
        }  # fmt: skip
        report = {"report": {"artifact": frozen_doc}}
        fake.script("claude-session", "status", {"doc": {"run": report}})
        fake.script(
            "claude-session", "exec",
            {"outcome": "done", "doc": report},
        )  # fmt: skip

    spy.before["exec"] = write_artifact
    code, doc, _ = draft(capsys, work)
    assert code == 0, doc
    assert doc["proposals"][0]["state"] == "ready"
    assert stored("state, outcome, rationale") == ("ready", "edit", "Clearer.")
    assert "forget" not in steps(fake)


def test_without_a_readable_frozen_file_the_default_step_fails_closed(
    fake: FakeScript, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = draft(capsys, work)  # the fake reports /fake/artifact/proposal.json: absent
    failed_with(code, doc, "artifact_invalid")
    assert steps(fake)[-1] == "forget"


# --- review round 1: costs, stale context, signals ---------------------------------------------


def test_a_failed_and_a_stale_row_keep_the_cost_and_turns_of_the_run(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(monkeypatch, Step(frozen, pairs(("zzz", "b"))))
    code, doc, _ = draft(capsys, work)
    failed_with(code, doc, "invalid_edit", "old_not_found")
    assert stored("cost_usd, num_turns") == (0.01, 3)


def test_a_stale_row_keeps_the_cost_and_turns_of_the_run(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    install(
        monkeypatch, Step(frozen, before=lambda p: Path(p.resolved.path).write_text(TEXT + "x\n"))
    )
    code, doc, _ = draft(capsys, work)
    stale_ok(code, doc)
    assert stored("cost_usd, num_turns") == (0.01, 3)


def test_a_context_that_cannot_be_built_at_step_8_counts_as_stale(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    def broken(_prepared: Any) -> None:
        def boom(*_a: Any, **_k: Any) -> Any:
            raise OSError("no context")

        monkeypatch.setattr(artifact.resolve, "build_context", boom)

    install(monkeypatch, Step(frozen, before=broken))
    code, doc, _ = draft(capsys, work)
    stale_ok(code, doc)


def test_a_signal_during_the_edit_rules_fails_the_row_interrupted_and_is_reraised(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from self_improve.sigexit import SignalExit

    def term(*_a: Any, **_k: Any) -> Any:
        raise SignalExit(143)

    monkeypatch.setattr(artifact.edit, "apply_pairs", term)
    install(monkeypatch, Step(frozen))
    path = skill(work, "demo", TEXT)
    code = main(["propose", RETRO, "--candidate", "c1", "--target", str(path)])
    assert code == 143
    assert stored("state, reason") == ("failed", "interrupted")
    assert lease_count() == 0 and slots() == 1


def test_a_keyboard_interrupt_while_reading_fails_the_row_interrupted_and_is_reraised(
    fake: FakeScript, frozen: Path, work: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    def stop(*_a: Any, **_k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(artifact, "read_frozen", stop)
    install(monkeypatch, Step(frozen))
    path = skill(work, "demo", TEXT)
    code = main(["propose", RETRO, "--candidate", "c1", "--target", str(path)])
    assert code == 130
    assert stored("state, reason") == ("failed", "interrupted")
    assert lease_count() == 0 and slots() == 1


def test_the_json_depth_limit_is_eight_and_is_what_the_parser_gets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any deeper document is also schema-invalid, so the limit is only visible at the parser."""
    seen: list[int] = []
    real = parse.load_strict_json

    def spy_load(text: str, *, max_depth: int) -> Any:
        seen.append(max_depth)
        return real(text, max_depth=max_depth)

    monkeypatch.setattr(parse, "load_strict_json", spy_load)
    with pytest.raises(artifact.Failure):
        artifact.parse_document(b"[" * 9 + b"]" * 9)
    assert seen == [8] and artifact.MAX_JSON_DEPTH == 8
    assert real("[" * 8 + "]" * 8, max_depth=8) is not None
    with pytest.raises(parse.ParseError):
        real("[" * 9 + "]" * 9, max_depth=8)
