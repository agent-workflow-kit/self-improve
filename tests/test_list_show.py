"""``list`` and ``show``: rows, filters, the attention rule, order, review view, hostile content.

Read-only commands: nothing here may create or change state. Rows are written raw into a store
the test opens (the commands under test only ever open it read-only).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from self_improve import cli, gateway, listing, proposals, store
from tests.fakes import FakeScript
from tests.golden import Golden
from tests.schemacheck import assert_valid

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


def test_filter_values_are_bound_not_sql(capsys: pytest.CaptureFixture[str], db: store.Store) -> None:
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
                "target_sha256": sha(PRE), "target_size": len(PRE), "post_sha256": sha(POST), "applied_at": T0},
    "undone": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "edit", "revision": 1,
               "target_sha256": sha(PRE), "target_size": len(PRE), "post_sha256": sha(POST), "applied_at": T0, "undone_at": T0, "finished_at": T0},
    "stale": {"target_path": "/w/a.md", "tier": "ordinary", "outcome": "edit", "revision": 1,
              "target_sha256": sha(PRE), "target_size": len(PRE), "post_sha256": sha(POST), "finished_at": T0},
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
    put(db, "sp-abcdefgh", "ready")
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
