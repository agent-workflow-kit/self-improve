"""``list`` and ``show``: rows, filters, the attention rule, order, review view, hostile content.

Read-only commands: nothing here may create or change state. Rows are written raw into a store
the test opens (the commands under test only ever open it read-only).
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from self_improve import cli, gateway, listing, proposals, render, showview, store
from self_improve.errors import CliError
from tests.fakes import FakeScript
from tests.golden import Golden
from tests.schemacheck import assert_valid
from tests.schemacheck import errors as schema_errors

NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
KEY = "a" * 64
SNAPSHOT: dict[str, Any] = {
    "target_class": "skill",
    "target_hint": "demo",
    "proposal": "Run tests first.\nThen commit.",
    "findings": [
        {"id": "f1", "title": "Skipped tests", "detail": None},
        {"id": "f2", "title": None, "detail": None},
    ],
    "risk": "medium",
    "sessions": ["s1"],
}
PRE = "# Review\n\nAlways run tests.\nKeep notes short.\n\nDone.\n"
PAIRS = [{"old": "Always run tests.", "new": "Run tests first."}]
POST = PRE.replace("Always run tests.", "Run tests first.")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch, isolated_environment: Path) -> None:
    monkeypatch.setattr(gateway, "now", lambda: NOW)
    for d in (isolated_environment, isolated_environment / ".config"):
        d.chmod(0o755)


@pytest.fixture
def db(isolated_environment: Path) -> Iterator[store.Store]:
    with store.open_store() as s:
        yield s


def put(db: store.Store, pid: str, state: str, **kw: Any) -> None:
    row: dict[str, Any] = {
        "id": pid,
        "retro_id": "ra-aaaaaaaa",
        "retro_key": KEY,
        "candidate_id": "c1",
        "candidate": json.dumps(SNAPSHOT),
        "dedupe_key": pid,
        "state": state,
        "target_path": None,
        "tier": None,
        "created_at": store.format_ts(T0),
        "updated_at": store.format_ts(T0),
    }
    for k, v in kw.items():
        row[k] = store.format_ts(v) if isinstance(v, datetime) else v
    cols = ", ".join(row)
    with db.write() as tx:
        tx.execute(
            f"INSERT INTO proposals ({cols}) VALUES ({', '.join('?' for _ in row)})",
            list(row.values()),
        )


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def listed(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    code, out, err = run(capsys, "--json", "list", *argv)
    assert code == 0, err
    doc = json.loads(out)
    assert_valid(doc, "cli/list.json")
    return doc


def ids(doc: dict[str, Any]) -> list[str]:
    return [r["id"] for r in doc["proposals"]]


# --- list ----------------------------------------------------------------------------------------


def test_no_store_lists_nothing_and_creates_nothing(
    capsys: pytest.CaptureFixture[str], isolated_environment: Path
) -> None:
    before = sorted(p for p in isolated_environment.rglob("*"))
    assert listed(capsys) == {"proposals": [], "truncated": False, "warnings": []}
    assert sorted(p for p in isolated_environment.rglob("*")) == before


def test_list_does_not_modify_the_database(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-aaaaaaaa", "ready")
    before = db.path.read_bytes()
    listed(capsys)
    assert db.path.read_bytes() == before


def test_rows_golden_and_no_text_or_session(
    capsys: pytest.CaptureFixture[str], db: store.Store, golden: Golden
) -> None:
    put(db, "sp-aaaaaaaa", "ready", target_path="/w/a.md", tier="ordinary", revision=2,
        labels='["k=v"]', rationale="SECRET RATIONALE", csession_id="cs-aaaaaaaa")  # fmt: skip
    put(db, "sp-bbbbbbbb", "unresolved", created_at=T0 + timedelta(minutes=1))
    doc = listed(capsys)
    golden.check_json("list_rows.json", doc)
    text = json.dumps(doc)
    assert "SECRET RATIONALE" not in text and "cs-aaaaaaaa" not in text
    for row in doc["proposals"]:
        assert set(row) == {
            "id", "state", "reason", "retro_id", "candidate_id", "target_path", "tier",
            "risk", "revision", "labels", "updated_at",
        }  # fmt: skip


def test_order_is_created_desc_then_id_and_total(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-cccccccc", "ready", created_at=T0)
    put(db, "sp-aaaaaaaa", "ready", created_at=T0)
    put(db, "sp-bbbbbbbb", "ready", created_at=T0 + timedelta(seconds=1))
    assert ids(listed(capsys)) == ["sp-bbbbbbbb", "sp-aaaaaaaa", "sp-cccccccc"]


def test_limit_and_truncated(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
    for i in range(3):
        put(db, f"sp-aaaaaaa{'abc'[i]}", "ready", created_at=T0 + timedelta(seconds=i))
    doc = listed(capsys, "--limit", "2")
    assert len(doc["proposals"]) == 2 and doc["truncated"] is True
    doc = listed(capsys, "--limit", "3")
    assert len(doc["proposals"]) == 3 and doc["truncated"] is False


def test_filters(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
    put(db, "sp-aaaaaaaa", "ready", target_path="/w/a.md", tier="ordinary", labels='["a=1","b=2"]')
    put(db, "sp-bbbbbbbb", "failed", retro_id="ra-bbbbbbbb", labels='["a=1"]')
    put(db, "sp-cccccccc", "stale", target_path="/w/c.md", tier="ordinary")
    assert set(ids(listed(capsys, "--state", "ready", "--state", "failed"))) == {
        "sp-aaaaaaaa", "sp-bbbbbbbb",
    }  # fmt: skip
    assert ids(listed(capsys, "--retro", "ra-bbbbbbbb")) == ["sp-bbbbbbbb"]
    assert ids(listed(capsys, "--target", "/w/c.md")) == ["sp-cccccccc"]
    assert set(ids(listed(capsys, "--label", "a=1"))) == {"sp-aaaaaaaa", "sp-bbbbbbbb"}
    assert ids(listed(capsys, "--label", "a=1", "--label", "b=2")) == ["sp-aaaaaaaa"]
    assert listed(capsys, "--state", "ready", "--label", "zz=1")["proposals"] == []


def test_filter_values_are_bound_not_sql(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-aaaaaaaa", "ready", target_path="/w/a.md", tier="ordinary")
    assert listed(capsys, "--target", "/w/a.md' OR '1'='1")["proposals"] == []


# The attention rule, table driven: (state, age of updated_at, expected).
SEVEN = timedelta(days=7)
ATTENTION_CASES = [
    ("ready", timedelta(0), True),
    ("ready", timedelta(days=400), True),
    ("failed", timedelta(0), True),
    ("failed", SEVEN - timedelta(microseconds=1), True),
    ("failed", SEVEN, True),
    ("failed", SEVEN + timedelta(microseconds=1), False),
    ("failed", timedelta(days=-1), True),
    ("unresolved", timedelta(0), False),
    ("stale", timedelta(0), False),
    ("drafting", timedelta(0), False),
    ("no_change", timedelta(0), False),
    ("refused", timedelta(0), False),
    ("rejected", timedelta(0), False),
    ("applied", timedelta(0), False),
    ("undone", timedelta(0), False),
]


@pytest.mark.parametrize(("state", "age", "expected"), ATTENTION_CASES)
def test_attention_rule(
    capsys: pytest.CaptureFixture[str], db: store.Store, state: str, age: timedelta, expected: bool
) -> None:
    put(db, "sp-aaaaaaaa", state, updated_at=NOW - age)
    assert (ids(listed(capsys, "--attention")) == ["sp-aaaaaaaa"]) is expected
    assert listing.is_attention(state, store.format_ts(NOW - age), NOW) is expected


def test_attention_combines_with_state_by_intersection(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-aaaaaaaa", "ready")
    put(db, "sp-bbbbbbbb", "failed", updated_at=NOW)
    assert ids(listed(capsys, "--attention", "--state", "failed")) == ["sp-bbbbbbbb"]
    assert listed(capsys, "--attention", "--state", "stale")["proposals"] == []


def test_attention_handles_short_fractions() -> None:
    cutoff = store.format_ts(NOW - SEVEN)
    assert listing.is_attention("failed", cutoff.replace(".000000Z", "Z"), NOW)
    assert not listing.is_attention("failed", "2026-06-03T11:59:59Z", NOW)


def test_expired_drafting_lease_still_shows_drafting(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-aaaaaaaa", "drafting", target_path="/w/a.md", tier="ordinary",
        created_at=T0 - timedelta(days=30), updated_at=T0 - timedelta(days=30))  # fmt: skip
    before = db.path.read_bytes()
    assert listed(capsys)["proposals"][0]["state"] == "drafting"
    assert db.path.read_bytes() == before


def test_newer_store_is_refused(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
    put(db, "sp-aaaaaaaa", "ready")
    with db.write() as tx:
        tx.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            [str(store.latest_version() + 1), store.VERSION_KEY],
        )
    db.close()
    code, out, _ = run(capsys, "--json", "list")
    assert code == 20
    assert json.loads(out)["error"]["details"]["reason"] == "store_newer"


@pytest.mark.parametrize(
    "tamper",
    [
        {"state": "bogus-secret"},
        {"labels": "not json bogus-secret"},
        {"labels": '["Bad Label bogus-secret"]'},
        {"retro_id": "bogus-secret"},
        {"revision": 99999},
        {"target_path": "relative-bogus-secret", "tier": "ordinary"},
    ],
)
def test_tampered_rows_fail_closed_without_echo(
    capsys: pytest.CaptureFixture[str], db: store.Store, tamper: dict[str, Any]
) -> None:
    put(db, "sp-aaaaaaaa", "ready")
    sets = ", ".join(f"{k} = ?" for k in tamper)
    with db.write() as tx:
        tx.execute(f"UPDATE proposals SET {sets}", list(tamper.values()))
    code, out, err = run(capsys, "--json", "list")
    assert code == 12
    assert "bogus-secret" not in out + err


@pytest.mark.parametrize("argv", [["list"], ["show", "sp-aaaaaaaa"]])
def test_tampered_row_is_a_permanent_store_unwritable_error(
    capsys: pytest.CaptureFixture[str], db: store.Store, argv: list[str]
) -> None:
    put(db, "sp-aaaaaaaa", "ready", target_path="/w/a.md", tier="ordinary")
    with db.write() as tx:
        tx.execute("UPDATE proposals SET state = ?", ["bogus-secret"])
    code, out, _ = run(capsys, "--json", *argv)
    assert code == 12
    details = json.loads(out)["error"]["details"]
    assert details["reason"] == "store_unwritable"
    assert details["retryable"] is False


def test_text_mode_escapes_the_path(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
    put(db, "sp-aaaaaaaa", "ready", target_path="/w/\x1b[31m‮a\n.md", tier="ordinary")
    code, out, _ = run(capsys, "list")
    assert code == 0
    assert out.isascii() and "\x1b" not in out
    assert "\\x1b" in out and "\\u202e" in out


def test_unsafe_config_is_a_warning(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    cfg = isolated_environment / ".config" / "self-improve"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("limits: {drafts_per_day: 5}\n")
    (cfg / "config.yaml").chmod(0o666)
    assert listed(capsys)["warnings"] == ["config_unsafe"]


def test_list_and_show_never_call_session_audit(
    capsys: pytest.CaptureFixture[str], db: store.Store, fake_script: FakeScript
) -> None:
    put(db, "sp-aaaaaaaa", "ready")
    run(capsys, "list")
    run(capsys, "show", "sp-aaaa")
    assert fake_script.calls("session-audit") == []


# --- show ----------------------------------------------------------------------------------------

HASHES = {"target_sha256": sha(PRE), "target_size": len(PRE), "post_sha256": sha(POST)}
STATES_WITH_ROW: dict[str, dict[str, Any]] = {
    "unresolved": {},
    "drafting": {"target_path": "/w/a.md", "tier": "ordinary"},
    "refused": {"reason": "refused_target", "target_path": "/w/a.md", "tier": "refused",
                "finished_at": T0,
                "refusal": '{"rule":"ssh_dir","plugin":null,"version":null,"source":null}'},
    "failed": {"reason": "invalid_edit", "target_path": "/w/a.md", "tier": "ordinary",
               "finished_at": T0},
    "no_change": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "no_change",
                  "rationale": "Nothing concrete."},
    "rejected": {"reason": "user", "finished_at": T0},
    "ready": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "edit", "revision": 1,
              "rationale": "Because.", "replacements": json.dumps(PAIRS), "pre_sha256": sha(PRE),
              "post_sha256": sha(POST), "plan_sha256": "c" * 64, "target_sha256": sha(PRE),
              "target_size": len(PRE)},
    "applied": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "edit", "revision": 1,
                **HASHES, "applied_at": T0},
    "undone": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "edit", "revision": 1,
               **HASHES, "applied_at": T0, "undone_at": T0, "finished_at": T0},
    "stale": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "edit", "revision": 1,
              **HASHES, "finished_at": T0},
}  # fmt: skip


def shown(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    return run(capsys, "show", *argv)


@pytest.mark.parametrize("state", sorted(STATES_WITH_ROW))
def test_review_view_golden_and_json_per_state(
    capsys: pytest.CaptureFixture[str], db: store.Store, golden: Golden, state: str
) -> None:
    put(db, "sp-aaaaaaaa", state, **STATES_WITH_ROW[state])
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0, err
    golden.check(f"show/{state}.txt", out)
    code, out, err = run(capsys, "--json", "show", "sp-aaaaaaaa")
    assert code == 0, err
    doc = json.loads(out)
    assert_valid(doc, "cli/show.json")
    golden.check_json(f"show/{state}.json", doc)


def write_target(home: Path, text: str = PRE) -> str:
    path = home / "w" / "a.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    path.chmod(0o644)
    return str(path)


def ready_with_target(db: store.Store, path: str) -> None:
    kw = dict(STATES_WITH_ROW["ready"])
    kw["target_path"] = path
    put(db, "sp-aaaaaaaa", "ready", **kw)


def test_diff_from_the_live_pre_image(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path,
    golden: Golden,
) -> None:  # fmt: skip
    path = write_target(isolated_environment)
    ready_with_target(db, path)
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0, err
    out = out.replace(path, "/w/a.md")
    assert "== diff: +1 -1 lines, changed share 33.3% of 6 lines, 8 diff lines ==" in out
    assert "| -Always run tests." in out and "| +Run tests first." in out
    golden.check("show/ready_diff.txt", out)
    code, out, _ = run(capsys, "--json", "show", "--diff", "sp-aaaaaaaa")
    doc = json.loads(out.replace(path, "/w/a.md"))
    assert_valid(doc, "cli/show.json")
    assert doc["changed_lines"] == 2 and doc["changed_ratio"] == pytest.approx(2 / 6)
    assert doc["diff"].startswith("@@ -1,6 +1,6 @@\n")
    golden.check_json("show/ready_diff.json", doc)
    assert "diff" not in json.loads(run(capsys, "--json", "show", "sp-aaaaaaaa")[1])


def test_changed_target_shows_no_diff_and_says_so(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    path = write_target(isolated_environment, PRE + "extra\n")
    ready_with_target(db, path)
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0 and "== diff" not in out and "not shown" in err
    code, out, _ = run(capsys, "--json", "show", "--diff", "sp-aaaaaaaa")
    doc = json.loads(out)
    assert "diff" not in doc and doc["changed_lines"] is None


def test_missing_target_shows_no_diff(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    ready_with_target(db, str(isolated_environment / "w" / "gone.md"))
    code, out, _ = shown(capsys, "sp-aaaaaaaa")
    assert code == 0 and "== diff" not in out


def test_refused_tier_target_is_never_read(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    path = write_target(isolated_environment)
    kw = dict(STATES_WITH_ROW["ready"], target_path=path, tier="refused")
    put(db, "sp-aaaaaaaa", "ready", **kw)
    assert "== diff" not in shown(capsys, "sp-aaaaaaaa")[1]


def test_tampered_pairs_show_no_diff(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    path = write_target(isolated_environment)
    ready_with_target(db, path)
    with db.write() as tx:
        tx.execute(
            "UPDATE proposals SET replacements = ?",
            [json.dumps([{"old": "Always run tests.", "new": "evil"}])],
        )
    assert "== diff" not in shown(capsys, "sp-aaaaaaaa")[1]


def test_warnings_from_the_diff_and_the_revision_error(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    path = write_target(isolated_environment)
    ready_with_target(db, path)
    err = json.dumps({"reason": "session_failed", "run": 2, "at": store.format_ts(T0)})
    with db.write() as tx:
        tx.execute("UPDATE proposals SET last_revision_error = ?", [err])
    doc = json.loads(run(capsys, "--json", "show", "sp-aaaaaaaa")[1])
    assert doc["warnings"] == ["last_revision_failed"]
    assert_valid(doc, "cli/show.json")


def test_trust_key_changed_warning(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    pre = '{\n  "hooks": 1,\n  "a": 2\n}\n'
    path = isolated_environment / "w"
    path.mkdir()
    target = path / "s.json"
    target.write_text(pre)
    target.chmod(0o644)
    post = pre.replace('"hooks": 1', '"hooks": 2')
    put(db, "sp-aaaaaaaa", "ready", target_path=str(target), tier="ordinary", outcome="edit",
        replacements=json.dumps([{"old": '"hooks": 1', "new": '"hooks": 2'}]),
        pre_sha256=sha(pre), post_sha256=sha(post), plan_sha256="c" * 64,
        target_sha256=sha(pre), target_size=len(pre))  # fmt: skip
    doc = json.loads(run(capsys, "--json", "show", "sp-aaaaaaaa")[1])
    assert "trust_key_changed" in doc["warnings"]
    assert_valid(doc, "cli/show.json")


def test_prefix_resolution(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
    put(db, "sp-abcdefgh", "ready", **STATES_WITH_ROW["ready"])
    for ref in ("sp-abcd", "sp-abcdefg", "sp-abcdefgh"):
        assert shown(capsys, ref)[0] == 0
    assert shown(capsys, "sp-abcx")[0] == 10


def test_unknown_id_without_a_store_is_exit_10(capsys: pytest.CaptureFixture[str]) -> None:
    assert shown(capsys, "sp-abcdefgh")[0] == 10


def test_ambiguous_prefix_exits_21_with_at_most_20_sorted(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    for c in alphabet[:25]:
        put(db, f"sp-abcd{c}aaa", "ready")
    code, out, _ = run(capsys, "--json", "show", "sp-abcd")
    assert code == 21
    matches = json.loads(out)["error"]["details"]["matches"]
    assert len(matches) == 20 and matches == sorted(matches)


HOSTILE = "\x1b]8;;http://x\x07link\x1b[2J ‮evil​😀\\<none>\r\n== warnings ==\n"


def test_hostile_content_is_escaped_and_json_is_valid(
    capsys: pytest.CaptureFixture[str], db: store.Store, golden: Golden
) -> None:
    snap = dict(SNAPSHOT, proposal=HOSTILE, findings=[{"id": "f1", "title": HOSTILE[:100],
                                                         "detail": HOSTILE}])  # fmt: skip
    put(db, "sp-aaaaaaaa", "no_change", target_path="/w/\x1b[31m.md", tier="ordinary",
        candidate=json.dumps(snap), rationale=HOSTILE, outcome="no_change")  # fmt: skip
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0, err
    assert out.isascii() and "\x1b" not in out and "\r" not in out
    lines = out.split("\n")
    assert lines.count("== warnings ==") == 1
    golden.check("show/hostile.txt", out)
    code, out, _ = run(capsys, "--json", "show", "sp-aaaaaaaa")
    assert out.isascii()
    doc = json.loads(out)
    assert_valid(doc, "cli/show.json")
    assert doc["rationale"] == HOSTILE


@pytest.mark.parametrize(
    "tamper",
    [
        {"rationale": "x" * 1001},
        {"replacements": '[{"old":"","new":"x"}]'},
        {"replacements": "not json bogus-secret"},
        {"labels": '["x"]'},
        {"context_paths": '["a","b","c","d","e"]'},
        {"state": "bogus-secret"},
        {"candidate": '{"bogus-secret":1}'},
        {"revision": -1},
    ],
)
def test_show_tampered_rows_fail_closed_without_echo(
    capsys: pytest.CaptureFixture[str], db: store.Store, tamper: dict[str, Any]
) -> None:
    put(db, "sp-aaaaaaaa", "ready", target_path="/w/a.md", tier="ordinary")
    sets = ", ".join(f"{k} = ?" for k in tamper)
    with db.write() as tx:
        tx.execute(f"UPDATE proposals SET {sets}", list(tamper.values()))
    for argv in (["show", "sp-aaaaaaaa"], ["--json", "show", "--diff", "sp-aaaaaaaa"]):
        code, out, err = run(capsys, *argv)
        assert code == 12
        assert "bogus-secret" not in out + err
        assert "unrecognized" in out + err or code == 12


def test_show_does_not_modify_the_database(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-aaaaaaaa", "drafting", target_path="/w/a.md", tier="ordinary")
    before = db.path.read_bytes()
    assert shown(capsys, "sp-aaaaaaaa")[0] == 0
    assert db.path.read_bytes() == before
    assert proposals.get(db.conn, "sp-aaaaaaaa") is not None


# --- item 1: the whole stored row is held to the schema ------------------------------------------

BAD = "bogus-secret"
RECORD = {"rule": "ssh_dir", "plugin": None, "version": None, "source": None}
TAMPER_MATRIX: list[tuple[str, dict[str, Any]]] = [
    ("ready", {"target_path": "relative-" + BAD}),
    ("ready", {"target_path": "/w/a\x00" + BAD + ".md"}),
    ("ready", {"target_path": ""}),
    ("ready", {"target_path": "/" + "a" * 4096}),
    ("ready", {"cost_usd": -1.0}),
    ("ready", {"cost_usd": BAD}),
    ("ready", {"num_turns": -1}),
    ("ready", {"num_turns": BAD}),
    ("ready", {"target_size": -1}),
    ("ready", {"target_size": BAD}),
    ("ready", {"target_size": 2**33}),
    ("ready", {"reason": "user"}),
    ("ready", {"source": BAD}),
    ("ready", {"runs": 1001}),
    ("ready", {"csession_id": BAD}),
    ("ready", {"outcome": None}),
    ("ready", {"plan_sha256": None}),
    ("ready", {"post_sha256": None}),
    ("ready", {"refusal": json.dumps(RECORD)}),
    ("ready", {"finished_at": T0}),
    ("ready", {"updated_at": BAD}),
    ("ready", {"labels": '["a=1","a=1"]'}),
    ("ready", {"last_revision_error": json.dumps({"reason": BAD, "run": 2, "at": "x"})}),
    ("ready", {"last_revision_error": "[]"}),
    ("ready", {"last_revision_error": json.dumps({"reason": "user", "run": 2,
                                                  "at": store.format_ts(T0)})}),
    ("ready", {"last_revision_error": json.dumps({"reason": "session_failed", "run": 1,
                                                  "at": store.format_ts(T0)})}),
    ("refused", {"refusal": json.dumps(dict(RECORD, rule="Bad " + BAD))}),
    ("refused", {"refusal": json.dumps({"rule": "ssh_dir"})}),
    ("refused", {"refusal": "[]"}),
    ("refused", {"refusal": None}),
    ("refused", {"reason": "user"}),
    ("refused", {"reason": None}),
    ("refused", {"finished_at": None}),
    ("failed", {"reason": "user"}),
    ("failed", {"reason": None}),
    ("rejected", {"reason": "invalid_edit"}),
    ("applied", {"applied_at": None}),
    ("applied", {"post_sha256": None}),
    ("applied", {"target_sha256": None}),
    ("applied", {"reason": "user"}),
    ("undone", {"undone_at": None}),
    ("undone", {"finished_at": None}),
    ("unresolved", {"plan_sha256": "c" * 64}),
    ("unresolved", {"outcome": "edit"}),
    ("unresolved", {"revision": 1}),
    ("unresolved", {"runs": 1}),
    ("unresolved", {"replacements": json.dumps(PAIRS)}),
    ("unresolved", {"target_path": "/w/a.md", "tier": "ordinary"}),
    ("unresolved", {"tier": "ordinary"}),
    ("no_change", {"outcome": "edit"}),
    ("no_change", {"rationale": None}),
    ("no_change", {"replacements": json.dumps(PAIRS)}),
    ("stale", {"plan_sha256": "c" * 64}),
    ("drafting", {"last_revision_error": json.dumps({"reason": "session_failed", "run": 2,
                                                     "at": store.format_ts(T0)})}),
]  # fmt: skip


@pytest.mark.parametrize(
    ("state", "tamper"), TAMPER_MATRIX, ids=[f"{i}-{s}" for i, (s, _) in enumerate(TAMPER_MATRIX)]
)
def test_show_holds_every_stored_value_to_the_schema(
    capsys: pytest.CaptureFixture[str], db: store.Store, state: str, tamper: dict[str, Any]
) -> None:
    put(db, "sp-aaaaaaaa", state, **{**STATES_WITH_ROW[state], **tamper})
    for argv in (["show", "sp-aaaaaaaa"], ["--json", "show", "--diff", "sp-aaaaaaaa"]):
        code, out, err = run(capsys, *argv)
        assert code == 12, (argv, out, err)
        assert BAD not in out + err


def test_non_finite_numbers_are_corrupt() -> None:
    base = json.loads((Path(__file__).parent / "golden" / "show" / "ready.json").read_text())
    for key in ("cost_usd", "changed_ratio"):
        for value in (float("inf"), float("nan")):
            obj = dict(base, **{key: value})
            with pytest.raises(Exception, match="unrecognized"):
                showview._check_object(obj)  # pyright: ignore[reportPrivateUsage]


HOSTILE_VALUES: list[Any] = [
    None, True, False, -1, 0, 1, 2, 3.0, 1.5, 2**33, "", " ", "x", "x\n", "a" * 5000, "\x00",
    [], {}, ["a"], [None], {"a": 1},
]  # fmt: skip


def _paths(doc: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Every path to a value, two levels deep (a field, and a member of an object or list)."""
    out: list[tuple[Any, ...]] = []
    if isinstance(doc, dict):
        for k, v in doc.items():
            out.append((*prefix, k))
            if len(prefix) < 1:
                out += _paths(v, (*prefix, k))
    elif isinstance(doc, list) and doc:
        out.append((*prefix, 0))
        if len(prefix) < 1:
            out += _paths(doc[0], (*prefix, 0))
    return out


def _mutate(doc: Any, path: tuple[Any, ...], value: Any, delete: bool = False) -> Any:
    out = copy.deepcopy(doc)
    node = out
    for step in path[:-1]:
        node = node[step]
    if delete:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return out


def _agree(obj: Any, schema: str, check: Any) -> None:
    valid = schema_errors(obj, schema) == []
    try:
        check(obj)
        accepted = True
    except Exception as exc:  # the corrupt-store error is the only expected refusal
        assert "unrecognized" in str(exc), exc
        accepted = False
    assert accepted == valid, (schema, obj, schema_errors(obj, schema)[:3])


def _golden_json(name: str) -> Any:
    return json.loads((Path(__file__).parent / "golden" / name).read_text())


def test_differential_proposal_check_matches_the_schema() -> None:
    check = showview._check_object  # pyright: ignore[reportPrivateUsage]
    schema = "defs.json#/$defs/proposal"
    bases = {s: _golden_json(f"show/{s}.json") for s in STATES_WITH_ROW}
    for base in bases.values():
        _agree(base, schema, check)
    for base in bases.values():
        for other in STATES_WITH_ROW:  # every state over every other state's fields
            _agree(dict(base, state=other), schema, check)
        for path in _paths(base):
            _agree(_mutate(base, path, None, delete=True), schema, check)
            for value in HOSTILE_VALUES:
                _agree(_mutate(base, path, value), schema, check)
    rng = random.Random(21)  # pairs of field changes reach the cross-field rules
    names = sorted(bases)
    for _ in range(400):
        obj = copy.deepcopy(bases[rng.choice(names)])
        for _ in range(2):
            path = rng.choice(_paths(obj))
            donors = [b[path[0]] for b in bases.values() if path[0] in b]
            obj = _mutate(obj, path, rng.choice([*HOSTILE_VALUES, *donors]))
        _agree(obj, schema, check)


def test_differential_row_check_matches_the_schema() -> None:
    schema = "defs.json#/$defs/row"
    rows = _golden_json("list_rows.json")["proposals"]
    assert rows
    for base in rows:
        _agree(base, schema, listing._check_row)  # pyright: ignore[reportPrivateUsage]
        for path in _paths(base):
            _agree(
                _mutate(base, path, None, delete=True), schema,
                listing._check_row,  # pyright: ignore[reportPrivateUsage]
            )  # fmt: skip
            for value in [*HOSTILE_VALUES, "ready", "bogus", "sp-aaaaaaaa", "a=", "tier"]:
                _agree(
                    _mutate(base, path, value), schema,
                    listing._check_row,  # pyright: ignore[reportPrivateUsage]
                )  # fmt: skip


# --- item 2: the tier is derived again, a stored tier never allows a read -------------------------


def write_at(home: Path, rel: str, text: str = PRE) -> str:
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o644)
    return str(path)


def write_config(home: Path, text: str) -> None:
    cfg = home / ".config" / "self-improve"
    cfg.mkdir(exist_ok=True)
    cfg.chmod(0o700)
    (cfg / "config.yaml").write_text(text)
    (cfg / "config.yaml").chmod(0o600)


@pytest.mark.parametrize(
    "rel",
    ["w/.env", "w/key.pem", "w/my-secret.md", ".SSH/x.md", "w/cfg-refused.md"],
)
def test_a_stored_ordinary_tier_never_opens_a_refused_path(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path, rel: str
) -> None:
    write_config(isolated_environment, "refuse_paths: ['~/w/cfg-refused.md']\n")
    path = write_at(isolated_environment, rel)
    ready_with_target(db, path)  # the stored tier says ordinary
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0, err
    assert "== diff" not in out and "Keep notes short." not in out
    assert showview.NOTES["refused"] in err
    code, out, _ = run(capsys, "--json", "show", "--diff", "sp-aaaaaaaa")
    assert "diff" not in json.loads(out) and "Keep notes short." not in out


# --- item 3: a long diff is shown cut, with a marker ----------------------------------------------


def test_a_diff_over_display_max_lines_is_cut_not_dropped(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    write_config(isolated_environment, "display: {max_lines: 3}\n")
    ready_with_target(db, write_target(isolated_environment))
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0 and "not shown" not in err, err
    assert "== diff:" in out and render.cut_marker(5, "lines") in out
    doc = json.loads(run(capsys, "--json", "show", "--diff", "sp-aaaaaaaa")[1])
    assert doc["changed_lines"] == 2
    assert render.cut_marker(5, "lines") in doc["diff"]
    assert_valid(doc, "cli/show.json")


# --- item 7: one fixed note per reason ---------------------------------------------------------

LONG_LINE = "x" * 3000 + "\n"
KEY_HEADER = "-----BEGIN " + "RSA PRIVATE " + "KEY-----"


def _reason_case(
    reason: str, db: store.Store, home: Path
) -> None:  # builds the stored row that yields the reason
    if reason == "refused":
        path = write_target(home)
        put(db, "sp-aaaaaaaa", "ready", **dict(STATES_WITH_ROW["ready"], target_path=path,
                                               tier="refused"))  # fmt: skip
    elif reason == "missing":
        ready_with_target(db, str(home / "w" / "gone.md"))
    elif reason == "changed":
        ready_with_target(db, write_target(home, PRE + "extra\n"))
    elif reason == "pairs_invalid":
        ready_with_target(db, write_target(home))
        with db.write() as tx:
            tx.execute("UPDATE proposals SET replacements = ?",
                       [json.dumps([{"old": "Always run tests.", "new": "evil"}])])  # fmt: skip
    elif reason == "secret":
        ready_with_target(db, write_target(home))
        with db.write() as tx:
            tx.execute("UPDATE proposals SET replacements = ?",
                       [json.dumps([{"old": "Always run tests.", "new": KEY_HEADER}])])  # fmt: skip
    else:
        pre = LONG_LINE + PRE
        path = write_target(home, pre)
        kw = dict(STATES_WITH_ROW["ready"], target_path=path, pre_sha256=sha(pre),
                  target_sha256=sha(pre), target_size=len(pre))  # fmt: skip
        put(db, "sp-aaaaaaaa", "ready", **kw)


@pytest.mark.parametrize("reason", showview.REASONS)
def test_each_reason_has_its_own_fixed_note_and_no_diff(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path, reason: str
) -> None:
    _reason_case(reason, db, isolated_environment)
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0 and "== diff" not in out
    assert err.strip() == showview.NOTES[reason]
    assert str(isolated_environment) not in err and KEY_HEADER not in out + err
    assert len(set(showview.NOTES.values())) == len(showview.REASONS)


# --- item 8: unsafe config and a newer store ---------------------------------------------------


def test_show_with_an_unsafe_config_warns(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    put(db, "sp-aaaaaaaa", "ready", **STATES_WITH_ROW["ready"])
    write_config(isolated_environment, "limits: {drafts_per_day: 5}\n")
    (isolated_environment / ".config" / "self-improve" / "config.yaml").chmod(0o666)
    code, out, err = run(capsys, "--json", "show", "sp-aaaaaaaa")
    assert code == 0
    doc = json.loads(out)
    assert doc["warnings"] == ["config_unsafe"]
    assert_valid(doc, "cli/show.json")
    code, out, err = shown(capsys, "sp-aaaaaaaa")
    assert code == 0 and "warning: config_unsafe" in err


def test_show_refuses_a_newer_store(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
    put(db, "sp-aaaaaaaa", "ready", **STATES_WITH_ROW["ready"])
    with db.write() as tx:
        tx.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            [str(store.latest_version() + 1), store.VERSION_KEY],
        )
    db.close()
    code, out, _ = run(capsys, "--json", "show", "sp-aaaaaaaa")
    assert code == 20
    assert json.loads(out)["error"]["details"]["reason"] == "store_newer"


# --- items 4 and 5: schema bounds ---------------------------------------------------------------


def test_summary_changed_ratio_is_not_capped_at_one() -> None:
    summary = {
        "proposal_id": "sp-aaaaaaaa", "revision": 1, "target_path": "/w/a.md", "pairs": 1,
        "added_lines": 6, "removed_lines": 0, "changed_ratio": 6.0, "diff_lines": 10,
        "new_text_bytes": 5, "risk": "high",
    }  # fmt: skip
    assert_valid(summary, "defs.json#/$defs/summary")


def test_an_empty_label_value_is_valid_in_list_and_show(
    capsys: pytest.CaptureFixture[str], db: store.Store
) -> None:
    put(db, "sp-aaaaaaaa", "ready", **{**STATES_WITH_ROW["ready"], "labels": '["a="]'})
    assert listed(capsys)["proposals"][0]["labels"] == ["a="]
    code, out, err = run(capsys, "--json", "show", "sp-aaaaaaaa")
    assert code == 0, err
    assert_valid(json.loads(out), "cli/show.json")


# --- item 6: list reads only the row columns ---------------------------------------------------


def test_list_does_not_read_the_model_text_columns(
    monkeypatch: pytest.MonkeyPatch, db: store.Store
) -> None:
    big = json.dumps([{"old": "o" * 65536, "new": "n" * 65536}] * 100)
    put(db, "sp-aaaaaaaa", "ready", replacements=big, rationale="r" * 1000)
    put(db, "sp-bbbbbbbb", "failed", reason="invalid_edit", finished_at=T0)

    def no_load(*_a: object, **_k: object) -> None:
        raise AssertionError("list must not load whole rows")

    monkeypatch.setattr(proposals, "_load", no_load)
    seen: list[str] = []
    db.conn.set_trace_callback(seen.append)
    rows, truncated = listing.select(
        db.conn, states=[], retro=None, target=None, labels=[], attention=False, limit=1, now=NOW
    )
    db.conn.set_trace_callback(None)
    assert len(rows) == 1 and truncated is True
    sql = " ".join(seen)
    assert "FROM proposals" in sql
    for column in ("replacements", "rationale", "plan_sha256", "context_paths"):
        assert column not in sql


def test_show_reports_the_staged_context_warnings(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path
) -> None:
    path = write_target(isolated_environment)
    ready_with_target(db, path)
    with db.write() as tx:
        tx.execute(
            "UPDATE proposals SET context_warnings = ?",
            ['["context_truncated","context_skipped"]'],
        )
    doc = json.loads(run(capsys, "--json", "show", "sp-aaaaaaaa")[1])
    assert doc["warnings"] == ["context_truncated", "context_skipped"]
    assert_valid(doc, "cli/show.json")


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        '["other"]',
        '{"a": 1}',
        '"context_skipped"',
        "[[1]]",
        "[{}]",
        "[1]",
        "[null]",
        "[[]]",
        "[" * 100_000 + "]" * 100_000,
        '["context_skipped", {"x": 1}]',
    ],
)
def test_show_fails_closed_on_a_damaged_context_warnings_value(
    capsys: pytest.CaptureFixture[str], db: store.Store, isolated_environment: Path, bad: str
) -> None:
    path = write_target(isolated_environment)
    ready_with_target(db, path)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET context_warnings = ?", [bad])
    code, out, _ = run(capsys, "--json", "show", "sp-aaaaaaaa")
    assert code == 12 and "other" not in out


@pytest.mark.parametrize("bad", ["[[1]]", "[{}]", "[" * 100_000 + "]" * 100_000, "[1.5]"])
def test_stored_context_warnings_fail_closed_without_echoing_the_value(bad: str) -> None:
    row = proposals.Proposal({"context_warnings": bad})
    with pytest.raises(CliError) as caught:
        proposals.stored_context_warnings(row)
    assert "1.5" not in str(caught.value)
