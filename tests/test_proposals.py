from __future__ import annotations

import sqlite3
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from self_improve import gateway, leases, proposals, store
from self_improve.errors import CliError
from self_improve.proposals import EVENTS, STATES, SlotPolicy, TargetInfo

from . import schemacheck

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
RETRO = "ra-aaaaaaaa"
KEY = "a" * 64
SNAPSHOT: dict[str, Any] = {
    "target_class": "skill",
    "target_hint": "demo",
    "proposal": "Tighten the demo skill.",
    "findings": [{"id": "f1", "title": "t", "detail": None}],
    "risk": "medium",
    "sessions": ["s1"],
}


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(gateway, "now", lambda: c.now)
    return c


@pytest.fixture
def db(isolated_environment: Path, clock: Clock) -> Iterator[store.Store]:
    with store.open_store() as s:
        yield s


def reason(exc: pytest.ExceptionInfo[CliError]) -> str:
    return exc.value.details["reason"]


def raw(
    db: store.Store,
    pid: str,
    state: str,
    *,
    retro: str = RETRO,
    cand: str = "c1",
    target: str | None = None,
    created: datetime = T0,
    updated: datetime | None = None,
    finished: datetime | None = None,
    applied_at: datetime | None = None,
    again: int = 0,
) -> None:
    ts = store.format_ts
    with db.write() as tx:
        tx.execute(
            "INSERT INTO proposals (id, retro_id, retro_key, candidate_id, candidate, dedupe_key,"
            " state, target_path, tier, created_at, updated_at, finished_at, applied_at, again)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                pid, retro, KEY, cand, '{"risk":"high"}',
                proposals.dedupe_key(retro, cand, target), state, target,
                "ordinary" if target else None, ts(created), ts(updated or created),
                ts(finished) if finished else None, ts(applied_at) if applied_at else None, again,
            ),
        )  # fmt: skip


def state_of(db: store.Store, pid: str) -> str:
    return db.conn.execute("SELECT state FROM proposals WHERE id = ?", (pid,)).fetchone()[0]


def info(path: str = "/t/SKILL.md", **kw: Any) -> TargetInfo:
    if kw.get("refused_reason") and "refusal" not in kw:
        kw["refusal"] = REFUSAL
    tier = "refused" if kw.get("refused_reason") else "ordinary"
    return TargetInfo(path, tier, "flag", "b" * 64, 10, **kw)


def run_propose(db: store.Store, **kw: Any) -> proposals.Proposed:
    args: dict[str, Any] = {
        "retro_id": RETRO, "retro_key": KEY, "candidate_id": "c1", "candidate": SNAPSHOT,
        "target": None, "resolved": None, "info": None, "slot": SlotPolicy("manual", 1000),
    }  # fmt: skip
    args.update(kw)
    return proposals.propose(db, **args)


# --- the transitions table, every event against every state ------------------------------------

REFUSAL = {"rule": "tier", "plugin": None, "version": None, "source": None}
REASON_FOR = {
    "start_draft": None,
    "resolve_refused": "refused_target",
    "resolve_superseded": "superseded",
    "draft_failed": "session_failed",
    "accept_refused": "refused_target",
    "accept_failed": "write_failed",
    "reject": "user",
    "supersede": "superseded",
    "expire": "expired",
}

# The table of interface.md, written out independently of the code under test.
EXPECTED_EDGES = {
    ("unresolved", "drafting"), ("unresolved", "refused"), ("unresolved", "rejected"),
    ("drafting", "ready"), ("drafting", "no_change"), ("drafting", "failed"),
    ("drafting", "stale"), ("ready", "applied"), ("ready", "stale"), ("ready", "refused"),
    ("ready", "failed"), ("applied", "undone"), ("ready", "ready"), ("no_change", "ready"),
    ("ready", "no_change"), ("no_change", "no_change"), ("no_change", "stale"),
    ("failed", "rejected"), ("stale", "rejected"), ("ready", "rejected"),
    ("no_change", "rejected"),
}  # fmt: skip


def test_table_matches_the_documented_edges() -> None:
    edges = {(s, e.to) for e in EVENTS.values() for s in e.sources}
    assert edges == EXPECTED_EDGES
    assert set(STATES) == {
        "unresolved", "refused", "drafting", "ready", "no_change", "failed", "stale",
        "applied", "rejected", "undone",
    }  # fmt: skip
    for state in ("refused", "rejected", "undone"):
        assert not any(state in e.sources for e in EVENTS.values())  # terminal: no way out
    for event in EVENTS.values():
        assert event.to not in ("unresolved",)


def _fire(db: store.Store, pid: str, event: str) -> proposals.Transitioned:
    spec = EVENTS[event]
    lease = leases.acquire(db, pid) if spec.writer == "holder" else None
    fields: dict[str, Any] | None = None
    if spec.sets_target:
        fields = {"target_path": "/t/new.md", "tier": "ordinary"}
    if spec.to == "refused":
        fields = {**(fields or {}), "tier": "refused", "refusal": REFUSAL}
    with db.write() as tx:
        return proposals.transition(
            tx, pid, event, lease=lease, reason=REASON_FOR.get(event), fields=fields
        )


@pytest.mark.parametrize("event", sorted(EVENTS))
@pytest.mark.parametrize("state", STATES)
def test_every_event_from_every_state(db: store.Store, event: str, state: str) -> None:
    raw(db, "sp-aaaaaaaa", state)
    before = db.conn.execute("SELECT * FROM proposals").fetchall()
    if state in EVENTS[event].sources:
        out = _fire(db, "sp-aaaaaaaa", event)
        assert out.state == EVENTS[event].to == state_of(db, "sp-aaaaaaaa")
    else:
        with pytest.raises(CliError) as exc:
            _fire(db, "sp-aaaaaaaa", event)
        assert exc.value.exit_code == 20 and reason(exc) == "not_ready"
        assert exc.value.details["state"] == state
        assert db.conn.execute("SELECT * FROM proposals").fetchall() == before


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_unknown_state_string_is_a_corrupt_store_and_never_echoed(
    db: store.Store, event: str
) -> None:
    raw(db, "sp-aaaaaaaa", "ready; DROP TABLE proposals--")
    with pytest.raises(CliError) as exc:
        _fire(db, "sp-aaaaaaaa", event)
    assert exc.value.exit_code == 12 and "DROP" not in exc.value.text()
    assert state_of(db, "sp-aaaaaaaa") == "ready; DROP TABLE proposals--"


def test_tampered_state_blocks_lookup_and_output(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "bogus", target="/t/a.md")
    with pytest.raises(CliError) as exc:
        proposals.lookup(db, RETRO, "c1", target=None, resolved=None, again=False)
    assert exc.value.exit_code == 12
    with pytest.raises(CliError):
        proposals.get(db.conn, "sp-aaaaaaaa")


def test_transition_unknown_proposal_is_not_found(db: store.Store) -> None:
    with pytest.raises(CliError) as exc, db.write() as tx:
        proposals.transition(tx, "sp-zzzzzzzz", "reject", reason="user")
    assert exc.value.exit_code == 10


def test_terminal_and_applied_timestamps(db: store.Store, clock: Clock) -> None:
    for pid, state, event in (
        ("sp-aaaaaaaa", "ready", "accept_stale"),
        ("sp-bbbbbbbb", "ready", "accept_applied"),
        ("sp-cccccccc", "drafting", "draft_ready"),
        ("sp-dddddddd", "applied", "undo_done"),
    ):
        raw(db, pid, state)
        _fire(db, pid, event)
    q = "SELECT finished_at, applied_at, undone_at, drafted_at FROM proposals WHERE id = ?"
    stamp = store.format_ts(T0)
    assert db.conn.execute(q, ("sp-aaaaaaaa",)).fetchone() == (stamp, None, None, None)
    assert db.conn.execute(q, ("sp-bbbbbbbb",)).fetchone() == (None, stamp, None, None)
    assert db.conn.execute(q, ("sp-cccccccc",)).fetchone() == (None, None, None, stamp)
    assert db.conn.execute(q, ("sp-dddddddd",)).fetchone() == (stamp, None, stamp, None)


def test_programmer_errors_write_nothing(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    other = leases.Lease("sp-bbbbbbbb", "x", 1, "", T0)
    cases: list[tuple[str, dict[str, Any]]] = [
        ("nope", {}),
        ("accept_applied", {}),  # holder event without a lease
        ("accept_applied", {"lease": other}),  # lease of another object
        ("reject", {"lease": lease, "reason": "user"}),  # free event with a lease
        ("reject", {}),  # reason required
        ("reject", {"reason": "expired"}),  # reason outside the set
        ("accept_applied", {"lease": lease, "reason": "user"}),  # no reason allowed
        ("accept_applied", {"lease": lease, "fields": {"state": "applied"}}),
        ("accept_applied", {"lease": lease, "fields": {"dedupe_key": "x"}}),
        ("accept_applied", {"lease": lease, "fields": {"target_path": "/x"}}),
        ("accept_applied", {"lease": lease, "fields": {"id": "sp-bbbbbbbb"}}),
        ("accept_applied", {"lease": lease, "fields": {"finished_at": "x"}}),
        ("accept_applied", {"lease": lease, "fields": {"replacements": "[]"}}),
        ("accept_refused", {"lease": lease, "reason": "user"}),
    ]
    for event, kwargs in cases:
        with pytest.raises(ValueError), db.write() as tx:
            proposals.transition(tx, "sp-aaaaaaaa", event, **kwargs)
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_payload_fields_are_bound_values_not_sql(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    evil = "x'); DROP TABLE proposals; --"
    with db.write() as tx:
        proposals.transition(
            tx, "sp-aaaaaaaa", "draft_ready", lease=lease,
            fields={"rationale": evil, "replacements": [{"a": evil}], "revision": 1},
        )  # fmt: skip
    row = db.conn.execute("SELECT rationale, revision FROM proposals").fetchone()
    assert tuple(row) == (evil, 1)


def test_sets_target_moves_the_dedupe_key(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "unresolved")
    _fire(db, "sp-aaaaaaaa", "start_draft")
    key = db.conn.execute("SELECT dedupe_key FROM proposals").fetchone()[0]
    assert key == proposals.dedupe_key(RETRO, "c1", "/t/new.md")


# --- who may write: lease fence and the lease-free rule ---------------------------------------


@pytest.mark.parametrize("event", [n for n, e in EVENTS.items() if e.writer == "free"])
def test_free_events_skip_live_lease_and_applies(db: store.Store, clock: Clock, event: str) -> None:
    spec = EVENTS[event]
    source = spec.sources[0]
    raw(db, "sp-aaaaaaaa", source)
    leases.acquire(db, "sp-aaaaaaaa")
    with pytest.raises(CliError) as exc:
        _fire(db, "sp-aaaaaaaa", event)
    assert exc.value.exit_code == 20 and reason(exc) == "already_running"
    assert state_of(db, "sp-aaaaaaaa") == source
    clock.advance(121)  # expired lease is free
    raw(db, "sp-bbbbbbbb", source)
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES ('a1', 'sp-bbbbbbbb', 'accept', '/t', 0, 't')"
        )
    with pytest.raises(CliError) as exc:
        _fire(db, "sp-bbbbbbbb", event)
    assert reason(exc) == "already_running"
    _fire(db, "sp-aaaaaaaa", event)
    assert state_of(db, "sp-aaaaaaaa") == spec.to


def test_holder_write_is_fenced_on_the_token(db: store.Store, clock: Clock) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    old = leases.acquire(db, "sp-aaaaaaaa")
    clock.advance(121)
    leases.acquire(db, "sp-aaaaaaaa")  # taken over after expiry
    with pytest.raises(CliError) as exc, db.write() as tx:
        proposals.transition(tx, "sp-aaaaaaaa", "draft_ready", lease=old)
    assert reason(exc) == "already_running" and state_of(db, "sp-aaaaaaaa") == "drafting"


def test_note_revision_error_keeps_state_and_clears_on_change(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    err = {"reason": "runner_lost", "run": 2, "at": store.format_ts(T0)}
    with db.write() as tx:
        proposals.note_revision_error(tx, "sp-aaaaaaaa", err, lease=lease)
    assert state_of(db, "sp-aaaaaaaa") == "ready"
    assert db.conn.execute("SELECT last_revision_error FROM proposals").fetchone()[0]
    with db.write() as tx:
        proposals.transition(tx, "sp-aaaaaaaa", "revise_ready", lease=lease)
    assert db.conn.execute("SELECT last_revision_error FROM proposals").fetchone()[0] is None
    raw(db, "sp-bbbbbbbb", "drafting")
    other = leases.acquire(db, "sp-bbbbbbbb")
    with pytest.raises(CliError), db.write() as tx:  # only ready or no_change
        proposals.note_revision_error(tx, "sp-bbbbbbbb", err, lease=other)


# --- ids ---------------------------------------------------------------------------------------


def test_resolve_ref_prefix_rules(db: store.Store) -> None:
    for pid in ("sp-aaaabbbb", "sp-aaaacccc", "sp-bbbbbbbb"):
        raw(db, pid, "ready", cand=pid[-1])
    assert proposals.resolve_ref(db.conn, "sp-bbbb") == "sp-bbbbbbbb"
    assert proposals.resolve_ref(db.conn, "sp-aaaabbbb") == "sp-aaaabbbb"
    with pytest.raises(CliError) as exc:
        proposals.resolve_ref(db.conn, "sp-aaaa")
    assert exc.value.exit_code == 21
    assert exc.value.details["matches"] == ["sp-aaaabbbb", "sp-aaaacccc"]
    with pytest.raises(CliError) as exc:
        proposals.resolve_ref(db.conn, "sp-zzzz")
    assert exc.value.exit_code == 10
    for bad in ("sp-aaa", "sp-", "", "sp-aaaa%", "sp-aaaa\n", "sp-AAAA", "sp-aaaa'--"):
        with pytest.raises(CliError) as exc:
            proposals.resolve_ref(db.conn, bad)
        assert exc.value.exit_code == 2


def test_resolve_ref_ambiguity_is_capped_at_twenty_sorted(db: store.Store) -> None:
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    for ch in alphabet:
        raw(db, f"sp-aaaa{ch}aaa", "ready", retro=f"ra-{ch}aaaaaaa")
    with pytest.raises(CliError) as exc:
        proposals.resolve_ref(db.conn, "sp-aaaa")
    matches = exc.value.details["matches"]
    assert len(matches) == 20 and matches == sorted(matches)


def test_new_ids_match_the_grammar() -> None:
    from self_improve import idgrammar

    ids = {proposals.new_id() for _ in range(50)}
    assert len(ids) == 50 and all(idgrammar.PROPOSAL_ID_RE.fullmatch(i) for i in ids)


# --- creation ----------------------------------------------------------------------------------


def test_create_unresolved_has_no_lease_slot_or_source(db: store.Store) -> None:
    out = run_propose(db, slot=SlotPolicy("manual", 5))
    assert out.kind == "created" and out.lease is None
    p = out.proposal.data
    assert (p["state"], p["source"], p["revision"], p["runs"], p["finished_at"]) == (
        "unresolved", None, 0, 0, None,
    )  # fmt: skip
    assert p["dedupe_key"] == proposals.dedupe_key(RETRO, "c1", None)
    assert db.conn.execute("SELECT count(*) FROM draft_slots").fetchone()[0] == 0


def test_create_drafting_takes_lease_and_slot_together(db: store.Store) -> None:
    out = run_propose(db, target="/t/SKILL.md", info=info(), labels=["a=b", "a=b", "x=y"],
                      slot=SlotPolicy("manual", 5))  # fmt: skip
    assert out.lease is not None and leases.is_live(db, out.proposal.id)
    assert out.proposal.state == "drafting" and out.proposal.target_path == "/t/SKILL.md"
    assert db.conn.execute("SELECT source, count FROM draft_slots").fetchone() == ("manual", 1)
    assert proposals.to_object(out.proposal)["labels"] == ["a=b", "x=y"]


def test_create_refused_is_terminal_without_lease_or_slot(db: store.Store) -> None:
    refused = info("/h/.ssh/id_rsa", refused_reason="refused_target", refusal={
        "rule": "tier", "plugin": None, "version": None, "source": None})  # fmt: skip
    out = run_propose(db, target="/h/.ssh/id_rsa", info=refused, slot=SlotPolicy("manual", 5))
    assert out.proposal.state == "refused" and out.lease is None
    assert out.proposal.data["finished_at"] is not None
    assert out.proposal.data["reason"] == "refused_target"
    assert db.conn.execute("SELECT count(*) FROM draft_slots").fetchone()[0] == 0
    bad = info("/x", refused_reason="made_up")
    with pytest.raises(ValueError):
        run_propose(db, retro_id="ra-bbbbbbbb", target="/x", info=bad)


def test_creation_input_validation(db: store.Store) -> None:
    for kw in (
        {"retro_id": "ra-A"}, {"candidate_id": "c21"}, {"candidate_id": "c1; --"},
        {"labels": ["Bad Label"]}, {"labels": [f"k{i}=v" for i in range(65)]},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            run_propose(db, **kw)
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_injection_shaped_target_is_data(db: store.Store) -> None:
    evil = "/t/'; DROP TABLE proposals; --/SKILL.md"
    out = run_propose(db, target=evil, info=info(evil))
    assert out.proposal.target_path == evil
    with pytest.raises(CliError) as exc:  # live drafting: same key, found by bound value
        run_propose(db, target=evil, info=info(evil))
    assert reason(exc) == "already_running"
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1


def test_slot_hook_daily_limit_writes_no_row(db: store.Store) -> None:
    run_propose(db, target="/t/a.md", info=info("/t/a.md"), slot=SlotPolicy("manual", 1))
    with pytest.raises(CliError) as exc:
        run_propose(db, candidate_id="c2", target="/t/b.md", info=info("/t/b.md"),
                    slot=SlotPolicy("manual", 1))  # fmt: skip
    assert exc.value.exit_code == 20 and reason(exc) == "daily_limit"
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1
    assert db.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 1
    # unresolved and refused rows never spend a slot, even at the limit
    run_propose(db, candidate_id="c3", slot=SlotPolicy("manual", 1))
    assert db.conn.execute("SELECT sum(count) FROM draft_slots").fetchone()[0] == 1


def test_slots_count_per_utc_day_and_scan_has_its_own_cap(db: store.Store, clock: Clock) -> None:
    with db.write() as tx:
        proposals.reserve_slot(tx, SlotPolicy("scan", 10, 1))
        with pytest.raises(CliError) as exc:
            proposals.reserve_slot(tx, SlotPolicy("scan", 10, 1))
        assert reason(exc) == "daily_limit"
        proposals.reserve_slot(tx, SlotPolicy("manual", 10))  # scan cap does not bind manual
        with pytest.raises(CliError):  # manual and scan share limits.drafts_per_day
            proposals.reserve_slot(tx, SlotPolicy("manual", 2))
        with pytest.raises(CliError):
            proposals.reserve_slot(tx, SlotPolicy("manual", 0))
    clock.advance(86400)
    with db.write() as tx:
        proposals.reserve_slot(tx, SlotPolicy("manual", 2))
    days = db.conn.execute("SELECT day FROM draft_slots GROUP BY day").fetchall()
    assert len(days) == 2


def test_crash_between_insert_and_lease_leaves_nothing(
    db: store.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object) -> None:
        raise RuntimeError("crash")

    monkeypatch.setattr(leases, "acquire_in", boom)
    with pytest.raises(RuntimeError):
        run_propose(db, target="/t/a.md", info=info("/t/a.md"), slot=SlotPolicy("manual", 5))
    for table in ("proposals", "leases", "draft_slots"):
        assert db.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


# --- the lookup, table-driven ------------------------------------------------------------------

A, B = "/t/a.md", "/t/b.md"


def _rows(db: store.Store, rows: list[tuple[str, str, str | None, int]]) -> None:
    """(id, state, target, minutes after T0)."""
    for pid, state, target, minute in rows:
        raw(db, pid, state, target=target, created=T0 + timedelta(minutes=minute))


LOOKUP_CASES: list[tuple[str, list[tuple[str, str, str | None, int]], dict[str, Any], tuple]] = [
    # name, rows, call, expected (kind, row id, target, again)
    ("fresh, no target", [], {}, ("create", None, None, False)),
    ("fresh, flag target", [], {"target": A}, ("create", None, A, False)),
    ("fresh, resolved", [], {"resolved": B}, ("create", None, B, False)),
    ("fresh, flag beats resolved", [], {"target": A, "resolved": B}, ("create", None, A, False)),
    ("any proposal is returned without --target",
     [("sp-aaaaaaaa", "ready", A, 0), ("sp-bbbbbbbb", "rejected", B, 1)], {},
     ("existing", "sp-bbbbbbbb", None, False)),  # fmt: skip
    ("rejected row still dedupes", [("sp-aaaaaaaa", "rejected", A, 0)], {"target": A},
     ("existing", "sp-aaaaaaaa", None, False)),  # fmt: skip
    ("other target of the candidate is a new key",
     [("sp-aaaaaaaa", "ready", A, 0)], {"target": B}, ("create", None, B, False)),  # fmt: skip
    ("stale drafting row (lease expired) is returned",
     [("sp-aaaaaaaa", "drafting", A, 0)], {"target": A}, ("existing", "sp-aaaaaaaa", None, False)),
    ("flag target adopts the unresolved row",
     [("sp-aaaaaaaa", "unresolved", None, 0)], {"target": A},
     ("adopt", "sp-aaaaaaaa", A, False)),  # fmt: skip
    ("unresolved without flag is returned",
     [("sp-aaaaaaaa", "unresolved", None, 0)], {"resolved": A},
     ("existing", "sp-aaaaaaaa", None, False)),  # fmt: skip
    ("other retro is another candidate",
     [("sp-aaaaaaaa", "ready", A, 0)], {"retro": "ra-bbbbbbbb", "target": A},
     ("create", None, A, False)),  # fmt: skip
    ("other candidate id is another candidate",
     [("sp-aaaaaaaa", "ready", A, 0)], {"cand": "c2", "target": A},
     ("create", None, A, False)),  # fmt: skip
    # --again
    ("again reuses the newest target",
     [("sp-aaaaaaaa", "ready", A, 0), ("sp-bbbbbbbb", "failed", B, 1)], {"again": True},
     ("create", None, B, True)),  # fmt: skip
    ("again ignores targetless rows when reusing",
     [("sp-aaaaaaaa", "failed", A, 0), ("sp-bbbbbbbb", "unresolved", None, 1)],
     {"again": True}, ("create", None, A, True)),  # fmt: skip
    ("again flag beats the newest target",
     [("sp-aaaaaaaa", "ready", A, 0)], {"again": True, "target": B}, ("create", None, B, True)),
    ("again, nothing, resolved", [], {"again": True, "resolved": B}, ("create", None, B, True)),
    ("again, nothing at all", [], {"again": True}, ("create", None, None, True)),
    ("again returns the newest unresolved, no pile-up",
     [("sp-aaaaaaaa", "unresolved", None, 0), ("sp-bbbbbbbb", "unresolved", None, 1)],
     {"again": True}, ("existing", "sp-bbbbbbbb", None, False)),  # fmt: skip
    ("again with a flag ignores unresolved rows",
     [("sp-aaaaaaaa", "unresolved", None, 0)], {"again": True, "target": A},
     ("create", None, A, True)),  # fmt: skip
    # retro --again re-run: same content key, new retro id and candidate ids: nothing matches
    ("re-run retro: new retro id, same candidate id, same retro_key",
     [("sp-aaaaaaaa", "applied", A, 0)], {"retro": "ra-cccccccc", "again": True},
     ("create", None, None, True)),  # fmt: skip
    ("re-run retro: new retro id and new candidate id, same retro_key, no target",
     [("sp-aaaaaaaa", "applied", A, 0)], {"retro": "ra-cccccccc", "cand": "c2", "again": True},
     ("create", None, None, True)),  # fmt: skip
    ("re-run retro without --again: new retro id and candidate id",
     [("sp-aaaaaaaa", "applied", A, 0)], {"retro": "ra-cccccccc", "cand": "c2"},
     ("create", None, None, False)),  # fmt: skip
]  # fmt: skip


@pytest.mark.parametrize("case", LOOKUP_CASES, ids=[c[0] for c in LOOKUP_CASES])
def test_lookup_table(db: store.Store, case: Any) -> None:
    _name, rows, call, (kind, pid, target, again) = case
    _rows(db, rows)
    d = proposals.decide(
        db.conn, call.get("retro", RETRO), call.get("cand", "c1"),
        target=call.get("target"), resolved=call.get("resolved"), again=call.get("again", False),
    )  # fmt: skip
    assert d.kind == kind and d.again == again
    if kind == "existing":
        assert d.proposal is not None and d.proposal.id == pid
    elif kind == "adopt":
        assert d.proposal is not None and d.proposal.id == pid and d.target == target
    else:
        assert d.target == target


def test_live_drafting_match_is_already_running_in_every_mode(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting", target=A)
    leases.acquire(db, "sp-aaaaaaaa")
    calls: list[dict[str, Any]] = [{"target": A}, {}, {"again": True}, {"again": True, "target": A}]
    for call in calls:
        with pytest.raises(CliError) as exc:
            proposals.decide(
                db.conn, RETRO, "c1", target=call.get("target"), resolved=None,
                again=call.get("again", False),
            )  # fmt: skip
        assert exc.value.exit_code == 20 and reason(exc) == "already_running"
    # another target is a different key
    assert (
        proposals.decide(db.conn, RETRO, "c1", target=B, resolved=None, again=False).kind
        == "create"
    )


def test_again_checks_every_row_of_the_key_not_just_the_newest(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting", target=A, created=T0)  # older, live
    leases.acquire(db, "sp-aaaaaaaa")
    raw(db, "sp-bbbbbbbb", "failed", target=A, created=T0 + timedelta(minutes=1))
    with pytest.raises(CliError) as exc:
        proposals.decide(db.conn, RETRO, "c1", target=A, resolved=None, again=True)
    assert reason(exc) == "already_running"


def test_newest_is_greatest_created_at_ties_broken_by_id(db: store.Store) -> None:
    raw(db, "sp-bbbbbbbb", "ready", target=A, created=T0)
    raw(db, "sp-cccccccc", "failed", target=A, created=T0)
    raw(db, "sp-dddddddd", "failed", target=A, created=T0 - timedelta(seconds=1))
    d = proposals.decide(db.conn, RETRO, "c1", target=A, resolved=None, again=False)
    assert d.proposal is not None and d.proposal.id == "sp-cccccccc"  # tie: the greater id
    raw(db, "sp-aaaaaaaa", "failed", target=A, created=T0 + timedelta(microseconds=1))
    d = proposals.decide(db.conn, RETRO, "c1", target=A, resolved=None, again=False)
    assert d.proposal is not None and d.proposal.id == "sp-aaaaaaaa"  # time beats id


def test_resolve_helper_existing_proposal_wins_and_unresolved_is_superseded(
    db: store.Store,
) -> None:
    raw(db, "sp-aaaaaaaa", "unresolved")
    raw(db, "sp-bbbbbbbb", "ready", target=A)
    out = proposals.adopt_resolved(db, "sp-aaaaaaaa", info=info(A))
    assert out.kind == "existing" and out.proposal.id == "sp-bbbbbbbb"
    assert out.superseded_unresolved == "sp-aaaaaaaa"
    row = db.conn.execute("SELECT state, reason FROM proposals WHERE id='sp-aaaaaaaa'").fetchone()
    assert tuple(row) == ("rejected", "superseded")


def test_resolve_helper_moves_row_to_key_and_drafts(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "unresolved")
    out = proposals.adopt_resolved(db, "sp-aaaaaaaa", info=info(A), slot=SlotPolicy("manual", 3))
    assert out.kind == "adopted" and out.lease is not None
    assert out.proposal.state == "drafting" and out.proposal.id == "sp-aaaaaaaa"
    assert out.proposal.data["dedupe_key"] == proposals.dedupe_key(RETRO, "c1", A)
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1


def test_resolve_helper_refused_target_and_errors(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "unresolved")
    out = proposals.adopt_resolved(db, "sp-aaaaaaaa", info=info(A, refused_reason="plugin_cache"))
    assert out.proposal.state == "refused" and out.proposal.data["reason"] == "plugin_cache"
    with pytest.raises(CliError) as exc:
        proposals.adopt_resolved(db, "sp-aaaaaaaa", info=info(A))  # no longer unresolved
    assert reason(exc) == "not_ready"
    with pytest.raises(CliError) as exc:
        proposals.adopt_resolved(db, "sp-zzzzzzzz", info=info(A))
    assert exc.value.exit_code == 10
    raw(db, "sp-bbbbbbbb", "unresolved", cand="c2")
    raw(db, "sp-cccccccc", "drafting", cand="c2", target=A)
    leases.acquire(db, "sp-cccccccc")
    with pytest.raises(CliError) as exc:
        proposals.adopt_resolved(db, "sp-bbbbbbbb", info=info(A))
    assert reason(exc) == "already_running" and state_of(db, "sp-bbbbbbbb") == "unresolved"


def test_resolve_helper_daily_limit_leaves_row_unresolved(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "unresolved")
    with pytest.raises(CliError) as exc:
        proposals.adopt_resolved(db, "sp-aaaaaaaa", info=info(A), slot=SlotPolicy("manual", 0))
    assert reason(exc) == "daily_limit"
    assert state_of(db, "sp-aaaaaaaa") == "unresolved"
    assert db.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 0


def test_propose_adopts_unresolved_row_for_a_flag_target(db: store.Store) -> None:
    first = run_propose(db)
    out = run_propose(db, target=A, info=info(A))
    assert out.kind == "adopted" and out.proposal.id == first.proposal.id
    assert out.proposal.state == "drafting" and out.lease is not None


def test_propose_again_unresolved_returns_the_same_row(db: store.Store) -> None:
    first = run_propose(db)
    for _ in range(3):
        out = run_propose(db, again=True)
        assert out.kind == "existing" and out.proposal.id == first.proposal.id
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1


def test_propose_target_race_exits_already_running_without_writing(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "failed", target=A)
    # the caller prepared B (info) while the lookup now says --again reuses A
    with pytest.raises(CliError) as exc:
        run_propose(db, again=True, info=info(B))
    assert reason(exc) == "already_running"
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1


# --- --again flow and promotion ----------------------------------------------------------------


def _again_draft(db: store.Store, target: str = A) -> proposals.Proposed:
    out = run_propose(db, again=True, target=target, info=info(target))
    assert out.kind == "created" and out.proposal.again
    return out


def test_promotion_supersedes_only_documented_rows(db: store.Store) -> None:
    # same key: unresolved? no (key null); ready, no_change, failed, stale all go
    for pid, state in (("sp-1aaaaaaa", "ready"), ("sp-2aaaaaaa", "no_change"),
                       ("sp-3aaaaaaa", "failed"), ("sp-4aaaaaaa", "stale")):  # fmt: skip
        raw(db, pid, state, target=A, created=T0 - timedelta(hours=1))
    # the candidate's unresolved row
    raw(db, "sp-5aaaaaaa", "unresolved", created=T0 - timedelta(hours=1))
    raw(db, "sp-6aaaaaaa", "ready", target=B)  # other target: untouched
    raw(db, "sp-7aaaaaaa", "ready", target=A, retro="ra-bbbbbbbb")  # other retro: untouched
    raw(db, "sp-8aaaaaaa", "ready", target=A, cand="c2")  # other candidate: untouched
    raw(db, "sp-9aaaaaaa", "applied", target=A)  # applied is never superseded
    raw(db, "sp-baaaaaaa", "refused", target=A)  # nor refused, rejected, undone
    raw(db, "sp-caaaaaaa", "rejected", target=A)
    raw(db, "sp-daaaaaaa", "undone", target=A)
    out = _again_draft(db)
    assert out.lease is not None
    with db.write() as tx:
        res = proposals.transition(tx, out.proposal.id, "draft_ready", lease=out.lease)
    assert sorted(res.superseded) == ["sp-1aaaaaaa", "sp-2aaaaaaa", "sp-3aaaaaaa", "sp-4aaaaaaa",
                                      "sp-5aaaaaaa"]  # fmt: skip
    states = dict(db.conn.execute("SELECT id, state FROM proposals").fetchall())
    for pid in res.superseded:
        assert states[pid] == "rejected"
    reasons = {
        r[0]
        for r in db.conn.execute(
            "SELECT reason FROM proposals WHERE state='rejected' AND id < 'sp-a'"
        )
    }
    assert reasons == {"superseded"}
    assert [states[p] for p in ("sp-6aaaaaaa", "sp-7aaaaaaa", "sp-8aaaaaaa", "sp-9aaaaaaa")] == [
        "ready", "ready", "ready", "applied",
    ]  # fmt: skip
    assert states[out.proposal.id] == "ready"


def test_promotion_skips_live_lease_and_applies_rows(db: store.Store, clock: Clock) -> None:
    old = T0 - timedelta(hours=1)  # older than the promoted row (the clock is T0)
    raw(db, "sp-1aaaaaaa", "ready", target=A, created=old)
    raw(db, "sp-2aaaaaaa", "ready", target=A, created=old)
    raw(db, "sp-3aaaaaaa", "ready", target=A, created=old)
    leases.acquire(db, "sp-1aaaaaaa")  # an edit run holds it
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES ('a1', 'sp-2aaaaaaa', 'accept', '/t', 0, 't')"
        )
    out = _again_draft(db)
    with db.write() as tx:
        res = proposals.transition(tx, out.proposal.id, "draft_ready", lease=out.lease)
    assert res.superseded == ("sp-3aaaaaaa",)
    assert state_of(db, "sp-1aaaaaaa") == "ready" and state_of(db, "sp-2aaaaaaa") == "ready"


def test_no_change_and_plain_drafts_supersede_nothing(db: store.Store) -> None:
    raw(db, "sp-1aaaaaaa", "ready", target=A)
    out = _again_draft(db)
    with db.write() as tx:
        res = proposals.transition(tx, out.proposal.id, "draft_no_change", lease=out.lease)
    assert res.superseded == () and state_of(db, "sp-1aaaaaaa") == "ready"
    # a first (not --again) draft reaching ready supersedes nothing either
    raw(db, "sp-2aaaaaaa", "ready", target=B)
    plain = run_propose(db, candidate_id="c1", target=B, again=False, info=info(B))
    assert plain.kind == "existing"  # dedupe returned the ready row: no pile-up
    raw(db, "sp-3aaaaaaa", "failed", target="/t/c.md", cand="c3")
    p2 = run_propose(db, candidate_id="c3", target="/t/d.md", info=info("/t/d.md"))
    with db.write() as tx:
        res = proposals.transition(tx, p2.proposal.id, "draft_ready", lease=p2.lease)
    assert res.superseded == ()


def test_promotion_crash_rolls_back_the_state_write(
    db: store.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw(db, "sp-1aaaaaaa", "ready", target=A)
    out = _again_draft(db)
    real = proposals.transition

    def flaky(tx: sqlite3.Connection, pid: str, event: str, **kw: Any) -> Any:
        if event == "supersede":
            raise RuntimeError("crash")
        return real(tx, pid, event, **kw)

    monkeypatch.setattr(proposals, "transition", flaky)
    with pytest.raises(RuntimeError), db.write() as tx:
        proposals.transition(tx, out.proposal.id, "draft_ready", lease=out.lease)
    assert state_of(db, out.proposal.id) == "drafting"  # not ready, not half-promoted
    assert state_of(db, "sp-1aaaaaaa") == "ready"


def test_again_flag_survives_for_recovery(db: store.Store) -> None:
    out = _again_draft(db)
    got = proposals.get(db.conn, out.proposal.id)
    assert got is not None and got.again
    plain = run_propose(db, candidate_id="c2", target=B, info=info(B))
    assert not plain.proposal.again


# --- concurrency -------------------------------------------------------------------------------


def test_concurrent_threads_create_one_active_proposal(isolated_environment: Path) -> None:
    with store.open_store():
        pass
    barrier = threading.Barrier(3)
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        with store.open_store() as s:
            barrier.wait(timeout=30)
            try:
                out = run_propose(s, target=A, info=info(A))
                tag = out.kind
            except CliError as exc:
                tag = exc.details["reason"]
            with lock:
                results.append(tag)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(results) == ["already_running", "already_running", "created"]
    with store.open_store() as s:
        assert (
            s.conn.execute("SELECT count(*) FROM proposals WHERE state='drafting'").fetchone()[0]
            == 1
        )
        assert s.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1


CHILD = textwrap.dedent(
    """
    import sys, time
    home, go = sys.argv[1], sys.argv[2]
    from self_improve import gateway, store, proposals
    gateway.home_dir = lambda: home
    from self_improve.errors import CliError
    from pathlib import Path
    with store.open_store() as s:
        print("ready", flush=True)
        deadline = time.monotonic() + 60
        while not Path(go).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        info = proposals.TargetInfo("/t/SKILL.md", "ordinary", "flag", "b" * 64, 10)
        try:
            out = proposals.propose(
                s, retro_id="ra-aaaaaaaa", retro_key="a" * 64, candidate_id="c1",
                candidate={
                    "target_class": "skill", "target_hint": "demo", "proposal": "p",
                    "findings": [{"id": "f1", "title": None, "detail": None}],
                    "risk": "high", "sessions": ["s1"],
                },
                target="/t/SKILL.md", resolved=None, info=info,
                slot=proposals.SlotPolicy("manual", 100),
            )
            print(out.kind, flush=True)
        except CliError as exc:
            print(exc.details["reason"], flush=True)
    """
)


@pytest.mark.process
def test_concurrent_processes_create_one_live_drafting_row(
    isolated_environment: Path, tmp_path: Path
) -> None:
    with store.open_store():
        pass
    go = tmp_path / "go"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, str(isolated_environment), str(go)],
            stdout=subprocess.PIPE,
            text=True,
        )  # fmt: skip
        for _ in range(3)
    ]
    try:
        for p in procs:
            assert p.stdout is not None
            assert p.stdout.readline().strip() == "ready"
        go.write_text("go")
        outs = []
        for p in procs:
            assert p.stdout is not None
            outs.append(p.stdout.readline().strip())
            p.wait(timeout=60)
    finally:
        for p in procs:
            if p.poll() is None:
                p.wait(timeout=30)  # our own child, by handle
    assert sorted(outs) == ["already_running", "already_running", "created"]
    with store.open_store() as s:
        rows = s.conn.execute("SELECT state FROM proposals").fetchall()
        assert [r[0] for r in rows] == ["drafting"]


def test_concurrent_transitions_one_winner(isolated_environment: Path, clock: Clock) -> None:
    with store.open_store() as s:
        raw(s, "sp-aaaaaaaa", "ready")
    barrier = threading.Barrier(3)
    results: list[str] = []
    lock = threading.Lock()

    def worker(event: str, reason_: str | None) -> None:
        with store.open_store() as s:
            barrier.wait(timeout=30)
            try:
                lease = (
                    leases.acquire(s, "sp-aaaaaaaa") if EVENTS[event].writer == "holder" else None
                )
                with s.write() as tx:
                    proposals.transition(tx, "sp-aaaaaaaa", event, lease=lease, reason=reason_)
                tag = "ok:" + event
            except CliError as exc:
                tag = exc.details["reason"]
            with lock:
                results.append(tag)

    work = [("reject", "user"), ("accept_applied", None), ("expire", "expired")]
    threads = [threading.Thread(target=worker, args=w) for w in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    ok = [r for r in results if r.startswith("ok:")]
    assert len(ok) == 1 and len(results) == 3
    final = EVENTS[ok[0][3:]].to
    with store.open_store() as s:
        assert state_of(s, "sp-aaaaaaaa") == final


# --- retention ---------------------------------------------------------------------------------

DAY = 86400


def test_expire_open_only_open_states_past_the_window(db: store.Store, clock: Clock) -> None:
    old = T0 - timedelta(days=61)
    for pid, state in (("sp-1aaaaaaa", "unresolved"), ("sp-2aaaaaaa", "ready"),
                       ("sp-3aaaaaaa", "no_change")):  # fmt: skip
        raw(db, pid, state, updated=old)
    for pid, state in (("sp-4aaaaaaa", "failed"), ("sp-5aaaaaaa", "stale"),
                       ("sp-6aaaaaaa", "drafting"), ("sp-7aaaaaaa", "applied"),
                       ("sp-8aaaaaaa", "refused")):  # fmt: skip
        raw(db, pid, state, updated=old)
    raw(db, "sp-9aaaaaaa", "ready", updated=T0 - timedelta(days=59))
    raw(db, "sp-baaaaaaa", "ready", updated=T0 - timedelta(days=60))  # exactly at the edge
    done = proposals.expire_open(db, open_seconds=60 * DAY)
    assert done == ["sp-1aaaaaaa", "sp-2aaaaaaa", "sp-3aaaaaaa"]
    rows = db.conn.execute(
        "SELECT id, state, reason, finished_at FROM proposals WHERE state='rejected'"
    ).fetchall()
    assert all(r[2] == "expired" and r[3] is not None for r in rows) and len(rows) == 3
    assert state_of(db, "sp-9aaaaaaa") == "ready" and state_of(db, "sp-baaaaaaa") == "ready"
    assert proposals.expire_open(db, open_seconds=60 * DAY) == []  # idempotent


def test_expire_skips_live_lease_and_applies(db: store.Store, clock: Clock) -> None:
    old = T0 - timedelta(days=90)
    for pid in ("sp-1aaaaaaa", "sp-2aaaaaaa", "sp-3aaaaaaa"):
        raw(db, pid, "ready", updated=old)
    leases.acquire(db, "sp-1aaaaaaa")
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES ('a1', 'sp-2aaaaaaa', 'accept', '/t', 0, 't')"
        )
    assert proposals.expire_open(db, open_seconds=60 * DAY) == ["sp-3aaaaaaa"]
    clock.advance(121)  # the lease expired: now free
    assert proposals.expire_open(db, open_seconds=60 * DAY) == ["sp-1aaaaaaa"]


def test_removable_ids_per_state(db: store.Store, clock: Clock) -> None:
    old = T0 - timedelta(days=100)
    new = T0 - timedelta(days=10)
    for pid, state in (("sp-1aaaaaaa", "refused"), ("sp-2aaaaaaa", "rejected"),
                       ("sp-3aaaaaaa", "failed"), ("sp-4aaaaaaa", "stale"),
                       ("sp-5aaaaaaa", "undone")):  # fmt: skip
        raw(db, pid, state, finished=old)
        raw(db, pid.replace("sp-", "sp-b"), state, finished=new, cand="c2")
    for pid, state in (("sp-6aaaaaaa", "ready"), ("sp-7aaaaaaa", "unresolved"),
                       ("sp-8aaaaaaa", "drafting"), ("sp-9aaaaaaa", "no_change")):  # fmt: skip
        raw(db, pid, state, updated=old, finished=old)  # never removable by retention
    raw(db, "sp-caaaaaaa", "applied", applied_at=T0 - timedelta(days=100))
    raw(db, "sp-daaaaaaa", "applied", applied_at=T0 - timedelta(days=95))  # inside max(90, 100)
    got = proposals.removable_ids(db, proposals_seconds=90 * DAY, backups_seconds=100 * DAY)
    assert got == ["sp-1aaaaaaa", "sp-2aaaaaaa", "sp-3aaaaaaa", "sp-4aaaaaaa", "sp-5aaaaaaa"]
    got = proposals.removable_ids(db, proposals_seconds=90 * DAY, backups_seconds=7 * DAY)
    assert "sp-caaaaaaa" in got and "sp-daaaaaaa" in got
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES ('a1', 'sp-1aaaaaaa', 'undo', '/t', 0, 't')"
        )
    leases.acquire(db, "sp-2aaaaaaa")
    got = proposals.removable_ids(db, proposals_seconds=90 * DAY, backups_seconds=100 * DAY)
    assert got == ["sp-3aaaaaaa", "sp-4aaaaaaa", "sp-5aaaaaaa"]


# --- output objects ----------------------------------------------------------------------------


def test_proposal_objects_validate_for_every_state(db: store.Store) -> None:
    out = run_propose(db, target=A, info=info(A), labels=["k=v"])
    assert out.lease is not None
    unresolved = run_propose(db, candidate_id="c2")
    refused = run_propose(
        db,
        candidate_id="c3",
        target="/h/.ssh/k",
        info=info(
            "/h/.ssh/k",
            refused_reason="refused_target",
            refusal={"rule": "tier", "plugin": None, "version": None, "source": None},
        ),
    )
    with db.write() as tx:
        proposals.transition(
            tx, out.proposal.id, "draft_ready", lease=out.lease,
            fields={"outcome": "edit", "rationale": "why", "revision": 1, "runs": 1,
                    "replacements": [{"old": "a", "new": "b"}], "plan_sha256": "d" * 64,
                    "post_sha256": "c" * 64, "csession_id": None},
        )  # fmt: skip
    for p in (out.proposal, unresolved.proposal, refused.proposal):
        fresh = proposals.get(db.conn, p.id)
        assert fresh is not None
        assert schemacheck.errors(proposals.to_object(fresh), "defs.json#/$defs/proposal") == []
        assert schemacheck.errors(proposals.to_row(fresh), "defs.json#/$defs/row") == []
    ready = proposals.get(db.conn, out.proposal.id)
    assert ready is not None and proposals.to_object(ready)["state"] == "ready"


def test_to_object_rejects_corrupt_json_and_missing_tier(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready", target=A)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET labels = 'not json'")
    p = proposals.get(db.conn, "sp-aaaaaaaa")
    assert p is not None
    with pytest.raises(CliError) as exc:
        proposals.to_object(p)
    assert exc.value.exit_code == 12
    with db.write() as tx:
        tx.execute("UPDATE proposals SET labels = '[]', tier = NULL")
    p = proposals.get(db.conn, "sp-aaaaaaaa")
    assert p is not None
    with pytest.raises(CliError):
        proposals.to_object(p)


def test_migration_two_is_additive_with_default(db: store.Store) -> None:
    cols = {r[1]: r for r in db.conn.execute("PRAGMA table_info(proposals)")}
    assert cols["again"][3] == 1 and cols["again"][4] == "0"


# --- review round 1 ----------------------------------------------------------------------------

EITHER = ["accept_stale", "accept_refused", "accept_failed"]


def _either_fields(event: str) -> dict[str, Any] | None:
    return {"tier": "refused", "refusal": REFUSAL} if event == "accept_refused" else None


def _either_reason(event: str) -> str | None:
    return {"accept_refused": "refused_target", "accept_failed": "invalid_edit"}.get(event)


def test_the_accept_step_events_are_written_by_either(db: store.Store) -> None:
    assert {n for n, e in EVENTS.items() if e.writer == "either"} == set(EITHER)
    assert EVENTS["accept_applied"].writer == "holder" and EVENTS["undo_done"].writer == "holder"


@pytest.mark.parametrize("event", EITHER)
def test_either_events_with_the_lease_are_fenced(db: store.Store, clock: Clock, event: str) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    old = leases.acquire(db, "sp-aaaaaaaa")
    clock.advance(121)
    leases.acquire(db, "sp-aaaaaaaa")  # taken over
    with pytest.raises(CliError) as exc, db.write() as tx:
        proposals.transition(tx, "sp-aaaaaaaa", event, lease=old, reason=_either_reason(event),
                             fields=_either_fields(event))  # fmt: skip
    assert reason(exc) == "already_running" and state_of(db, "sp-aaaaaaaa") == "ready"
    raw(db, "sp-bbbbbbbb", "ready", cand="c2")
    lease = leases.acquire(db, "sp-bbbbbbbb")
    with db.write() as tx:
        out = proposals.transition(
            tx,
            "sp-bbbbbbbb",
            event,
            lease=lease,
            reason=_either_reason(event),
            fields=_either_fields(event),
        )
    assert out.state == EVENTS[event].to
    other = leases.Lease("sp-cccccccc", "x", 1, "", T0)
    with pytest.raises(ValueError), db.write() as tx:
        proposals.transition(tx, "sp-aaaaaaaa", event, lease=other, reason=_either_reason(event),
                             fields=_either_fields(event))  # fmt: skip


@pytest.mark.parametrize("event", EITHER)
def test_either_events_without_the_lease_need_no_live_lease_and_no_applies(
    db: store.Store, clock: Clock, event: str
) -> None:  # R1
    raw(db, "sp-aaaaaaaa", "ready")
    leases.acquire(db, "sp-aaaaaaaa")
    with pytest.raises(CliError) as exc:
        _fire_either(db, "sp-aaaaaaaa", event)
    assert reason(exc) == "already_running"
    raw(db, "sp-bbbbbbbb", "ready", cand="c2")
    with db.write() as tx:
        tx.execute(
            "INSERT INTO applies (attempt_id, proposal_id, action, target_path, audit_offset,"
            " created_at) VALUES ('a1', 'sp-bbbbbbbb', 'accept', '/t', 0, 't')"
        )
    with pytest.raises(CliError) as exc:
        _fire_either(db, "sp-bbbbbbbb", event)
    assert reason(exc) == "already_running" and state_of(db, "sp-bbbbbbbb") == "ready"
    clock.advance(121)  # the lease expired
    assert _fire_either(db, "sp-aaaaaaaa", event).state == EVENTS[event].to


def _fire_either(db: store.Store, pid: str, event: str) -> proposals.Transitioned:
    with db.write() as tx:
        return proposals.transition(tx, pid, event, reason=_either_reason(event),
                                    fields=_either_fields(event))  # fmt: skip


def _ready(db: store.Store, cand: str = "c1") -> proposals.Proposed:
    out = run_propose(db, candidate_id=cand, target=A, info=info(A))
    assert out.lease is not None
    with db.write() as tx:
        proposals.transition(
            tx, out.proposal.id, "draft_ready", lease=out.lease,
            fields={"outcome": "edit", "rationale": "why", "revision": 1, "runs": 1,
                    "replacements": [{"old": "a", "new": "b"}], "plan_sha256": "d" * 64,
                    "post_sha256": "c" * 64},
        )  # fmt: skip
    return out


_FROM_READY = sorted(n for n, e in EVENTS.items() if "ready" in e.sources)
_NO_CHANGE_FIELDS = {"outcome": "no_change", "replacements": [], "rationale": "nothing"}


@pytest.mark.parametrize("event", _FROM_READY)
def test_every_edge_out_of_ready_yields_a_schema_valid_object(
    db: store.Store, clock: Clock, event: str
) -> None:  # R2
    out = _ready(db)
    spec = EVENTS[event]
    fields: dict[str, Any] = {}
    if spec.to == "no_change":
        fields = dict(_NO_CHANGE_FIELDS)
    if spec.to == "refused":
        fields = {"tier": "refused", "refusal": REFUSAL}
    lease = out.lease if spec.writer == "holder" else None
    if spec.writer != "holder":
        clock.advance(121)
    with db.write() as tx:
        proposals.transition(
            tx,
            out.proposal.id,
            event,
            lease=lease,
            reason=REASON_FOR.get(event) or ("invalid_edit" if event == "accept_failed" else None),
            fields=fields or None,
        )
    row = proposals.get(db.conn, out.proposal.id)
    assert row is not None
    assert schemacheck.errors(proposals.to_object(row), "defs.json#/$defs/proposal") == []
    if spec.to != "ready":
        assert row.data["plan_sha256"] is None


def test_plan_hash_cannot_be_set_on_a_non_ready_target(db: store.Store) -> None:
    out = _ready(db)
    with pytest.raises(ValueError), db.write() as tx:
        proposals.transition(tx, out.proposal.id, "accept_stale", lease=out.lease,
                             fields={"plan_sha256": "e" * 64})  # fmt: skip


def test_refused_transitions_require_a_valid_refusal(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    for fields in (None, {"refusal": None}, {"refusal": {"rule": "x"}},
                   {"refusal": {**REFUSAL, "rule": "Bad Rule"}},
                   {"refusal": {**REFUSAL, "extra": 1}}, {"refusal": "text"}):  # fmt: skip
        with pytest.raises(ValueError), db.write() as tx:
            proposals.transition(tx, "sp-aaaaaaaa", "accept_refused", reason="refused_target",
                                 fields=fields)  # fmt: skip
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def test_propose_requires_a_hex_retro_key(db: store.Store) -> None:
    for bad in (None, "", "A" * 64, "a" * 63, "a" * 65, "g" * 64, ("a" * 64) + "\n"):
        with pytest.raises(ValueError):
            run_propose(db, retro_key=bad)
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


@pytest.mark.parametrize(
    "bad",
    [
        info("/x", refused_reason="refused_target", refusal=None),  # refused needs a refusal
        TargetInfo("/x", "refused", "flag"),  # tier refused without a reason
        TargetInfo("/x", "ordinary", "flag", refused_reason="refused_target", refusal=REFUSAL),
        TargetInfo("", "ordinary", "flag", "b" * 64, 1),  # empty path
        TargetInfo("relative.md", "ordinary", "flag", "b" * 64, 1),
        TargetInfo("/x\ud800", "ordinary", "flag", "b" * 64, 1),  # lone surrogate
        TargetInfo("/x", "ordinary", "flag", "b" * 64, 1, ("/c\ud800",)),
        TargetInfo("/x", "ordinary", "flag", "B" * 64, 1),
        TargetInfo("/x", "ordinary", "flag", "b" * 64, -1),
        TargetInfo("/x", "bogus", "flag"),  # type: ignore[arg-type]
        TargetInfo("/x", "ordinary", "bogus"),  # type: ignore[arg-type]
        TargetInfo("/x", "ordinary", "flag", None, None, ("/a", "/b", "/c", "/d", "/e")),
        info("/x", refusal=REFUSAL),  # a refusal on a row that is not refused
    ],
)
def test_inconsistent_target_info_is_rejected_before_any_write(
    db: store.Store, bad: TargetInfo
) -> None:
    with pytest.raises(ValueError):
        run_propose(db, target=bad.path or None, info=bad)
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
    raw(db, "sp-aaaaaaaa", "unresolved", cand="c2")
    with pytest.raises(ValueError):
        proposals.adopt_resolved(db, "sp-aaaaaaaa", info=bad)
    assert state_of(db, "sp-aaaaaaaa") == "unresolved"


def test_unencodable_text_in_a_transition_payload_is_rejected(db: store.Store) -> None:
    out = _ready(db)
    with pytest.raises(ValueError), db.write() as tx:
        proposals.transition(tx, out.proposal.id, "revise_ready", lease=out.lease,
                             fields={"rationale": "x\ud800"})  # fmt: skip


_GOOD = {
    "target_class": "skill",
    "target_hint": "h",
    "proposal": "p",
    "findings": [{"id": "f1", "title": None, "detail": "d"}],
    "risk": "high",
    "sessions": ["s1"],
}


def _snap(**kw: Any) -> dict[str, Any]:
    out = {**_GOOD, **kw}
    for k in [k for k, v in out.items() if v is ...]:
        del out[k]
    return out


SNAPSHOT_CASES = [
    _snap(),
    _snap(risk="medium"),
    _snap(risk="low"),
    _snap(risk=...),
    _snap(extra=1),
    _snap(target_class="nope"),
    _snap(target_hint=""),
    _snap(target_hint="x" * 201),
    _snap(proposal="x" * 1501),
    _snap(findings=[]),
    _snap(findings=[{"id": "f1"}]),
    _snap(findings=[{"id": "f51", "title": None, "detail": None}]),
    _snap(findings=[{"id": "f1", "title": "", "detail": None}]),
    _snap(sessions=["s1", "s1"]),
    _snap(sessions=["s0"]),
    _snap(sessions=["s501"]),
    _snap(sessions=[]),
    _snap(sessions="s1"),
    _snap(findings="f1"),
]


@pytest.mark.parametrize("snap", SNAPSHOT_CASES)
def test_candidate_snapshot_check_agrees_with_the_schema(
    db: store.Store, snap: dict[str, Any]
) -> None:
    valid = schemacheck.errors(snap, "defs.json#/$defs/candidate_snapshot") == []
    if valid:
        assert run_propose(db, candidate=snap).kind == "created"
    else:
        with pytest.raises(ValueError):
            run_propose(db, candidate=snap)
        assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_to_row_and_to_object_fail_closed_on_a_candidate_without_risk(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "unresolved")  # the raw snapshot has no full shape
    p = proposals.get(db.conn, "sp-aaaaaaaa")
    assert p is not None
    with db.write() as tx:
        tx.execute("UPDATE proposals SET candidate = '{}'")
    p = proposals.get(db.conn, "sp-aaaaaaaa")
    assert p is not None
    for fn in (proposals.to_row, proposals.to_object):
        with pytest.raises(CliError) as exc:
            fn(p)
        assert exc.value.exit_code == 12


def test_a_model_row_needs_a_slot_policy(db: store.Store) -> None:
    with pytest.raises(ValueError):
        run_propose(db, target=A, info=info(A), slot=None)
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
    raw(db, "sp-aaaaaaaa", "unresolved", cand="c2")
    with pytest.raises(ValueError):
        proposals.adopt_resolved(db, "sp-aaaaaaaa", info=info(A), slot=None)
    assert state_of(db, "sp-aaaaaaaa") == "unresolved"
    assert db.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 0
    # rows that run no model never need one
    assert run_propose(db, candidate_id="c3", slot=None).kind == "created"
    refused = info("/r", refused_reason="refused_target")
    assert (
        run_propose(db, candidate_id="c4", target="/r", info=refused, slot=None).kind == "created"
    )


def test_slot_day_is_the_utc_day_of_an_aware_clock(db: store.Store) -> None:
    local = datetime(2026, 6, 1, 20, 0, tzinfo=timezone(timedelta(hours=-5)))  # 01:00 UTC, June 2
    with db.write() as tx:
        proposals.reserve_slot(tx, SlotPolicy("manual", 5), now=local)
    assert db.conn.execute("SELECT day FROM draft_slots").fetchone()[0] == "2026-06-02"


@pytest.mark.parametrize("seconds", [-1, 10**12, True, 1.5, "60"])
def test_retention_seconds_are_validated(db: store.Store, seconds: Any) -> None:
    with pytest.raises(ValueError):
        proposals.expire_open(db, open_seconds=seconds)
    with pytest.raises(ValueError):
        proposals.removable_ids(db, proposals_seconds=seconds, backups_seconds=1)
    with pytest.raises(ValueError):
        proposals.removable_ids(db, proposals_seconds=1, backups_seconds=seconds)


def test_draft_failed_takes_only_the_reasons_a_draft_can_produce(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    for bad in ("write_failed", "refused_target", "user", "bogus"):
        with pytest.raises(ValueError), db.write() as tx:
            proposals.transition(tx, "sp-aaaaaaaa", "draft_failed", lease=lease, reason=bad)
    assert state_of(db, "sp-aaaaaaaa") == "drafting"
    assert "invalid_edit" in EVENTS["draft_failed"].reasons  # a drafted edit can be invalid
    assert "write_failed" not in EVENTS["draft_failed"].reasons
    assert set(EVENTS["accept_failed"].reasons) == {"invalid_edit", "write_failed"}


def test_a_flag_target_without_matching_info_is_a_caller_bug(db: store.Store) -> None:
    for kw in ({"target": A, "info": None}, {"target": A, "info": info(B)}):
        with pytest.raises(ValueError):
            run_propose(db, **kw)
    assert db.conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


TAMPER = [
    ("reason", "'bogus'"),
    ("reason", "'x''; DROP TABLE proposals; --'"),
    ("tier", "'weird'"),
    ("source", "'elsewhere'"),
    ("created_at", "'yesterday'"),
    ("updated_at", "''"),
    ("finished_at", "'2026-13'"),
    ("drafted_at", "'x'"),
    ("applied_at", "'x'"),
    ("undone_at", "'x'"),
    ("outcome", "'maybe'"),
    ("target_sha256", "'xyz'"),
    ("post_sha256", "'xyz'"),
    ("plan_sha256", "'xyz'"),
]


@pytest.mark.parametrize(("column", "value"), TAMPER)
def test_tampered_columns_are_a_corrupt_store(db: store.Store, column: str, value: str) -> None:
    raw(db, "sp-aaaaaaaa", "ready", target=A)
    with db.write() as tx:
        tx.execute(f"UPDATE proposals SET {column} = {value}")
    with pytest.raises(CliError) as exc:
        proposals.get(db.conn, "sp-aaaaaaaa")
    assert exc.value.exit_code == 12 and "DROP" not in exc.value.text()
    assert "bogus" not in exc.value.text()


def test_promotion_also_happens_when_an_again_row_reaches_ready_by_edit(db: store.Store) -> None:
    raw(db, "sp-1aaaaaaa", "ready", target=A, created=T0 - timedelta(hours=1))
    out = _again_draft(db)
    with db.write() as tx:
        res = proposals.transition(tx, out.proposal.id, "draft_no_change", lease=out.lease)
    assert res.superseded == () and state_of(db, "sp-1aaaaaaa") == "ready"
    with db.write() as tx:
        res = proposals.transition(tx, out.proposal.id, "revise_ready", lease=out.lease)
    assert res.superseded == ("sp-1aaaaaaa",)
    assert state_of(db, "sp-1aaaaaaa") == "rejected" and state_of(db, out.proposal.id) == "ready"
    live = db.conn.execute("SELECT count(*) FROM proposals WHERE state = 'ready'").fetchone()[0]
    assert live == 1


def test_revise_ready_of_a_plain_row_supersedes_nothing(db: store.Store) -> None:
    raw(db, "sp-1aaaaaaa", "ready", target=A, cand="c1")
    raw(db, "sp-2aaaaaaa", "ready", target=A, cand="c1", created=T0 + timedelta(minutes=1))
    lease = leases.acquire(db, "sp-2aaaaaaa")
    with db.write() as tx:
        res = proposals.transition(tx, "sp-2aaaaaaa", "revise_ready", lease=lease)
    assert res.superseded == () and state_of(db, "sp-1aaaaaaa") == "ready"


def test_resolve_ref_fails_closed_on_a_stored_id_outside_the_grammar(db: store.Store) -> None:
    raw(db, "sp-aaaabbbb", "ready")
    raw(db, "sp-aaaa!!!!", "ready", cand="c2")
    with pytest.raises(CliError) as exc:
        proposals.resolve_ref(db.conn, "sp-aaaa")
    assert exc.value.exit_code == 12


def test_insert_retries_only_a_primary_key_collision(
    db: store.Store, monkeypatch: pytest.MonkeyPatch
) -> None:  # R14
    raw(db, "sp-aaaaaaaa", "ready", cand="c2")
    ids = iter(["sp-aaaaaaaa", "sp-aaaaaaaa", "sp-bbbbbbbb"])
    monkeypatch.setattr(proposals, "new_id", lambda: next(ids))
    assert run_propose(db).proposal.id == "sp-bbbbbbbb"
    with db.write() as tx:
        tx.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON proposals BEGIN SELECT RAISE(ABORT, 'no'); END"
        )
    calls = []
    monkeypatch.setattr(proposals, "new_id", lambda: calls.append(1) or "sp-cccccccc")
    with pytest.raises(sqlite3.IntegrityError):
        run_propose(db, candidate_id="c5")
    assert len(calls) == 1  # not retried


def test_editing_an_older_again_row_ready_supersedes_nothing_newer(db: store.Store) -> None:
    raw(db, "sp-1aaaaaaa", "ready", target=A, again=1)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET state = 'no_change' WHERE id = 'sp-1aaaaaaa'")
    raw(db, "sp-2aaaaaaa", "no_change", target=A, created=T0 + timedelta(minutes=5))
    raw(db, "sp-3aaaaaaa", "failed", target=A, created=T0 + timedelta(minutes=6))
    lease = leases.acquire(db, "sp-1aaaaaaa")
    with db.write() as tx:
        res = proposals.transition(tx, "sp-1aaaaaaa", "revise_ready", lease=lease)
    assert res.superseded == ()
    assert state_of(db, "sp-2aaaaaaa") == "no_change" and state_of(db, "sp-3aaaaaaa") == "failed"


def test_promotion_ties_on_created_at_are_broken_by_id(db: store.Store) -> None:
    raw(db, "sp-1aaaaaaa", "ready", target=A)
    raw(db, "sp-3aaaaaaa", "ready", target=A)
    raw(db, "sp-2aaaaaaa", "no_change", target=A, again=1)
    lease = leases.acquire(db, "sp-2aaaaaaa")
    with db.write() as tx:
        res = proposals.transition(tx, "sp-2aaaaaaa", "revise_ready", lease=lease)
    assert res.superseded == ("sp-1aaaaaaa",)
    assert state_of(db, "sp-3aaaaaaa") == "ready"


def test_accept_refused_forces_the_refused_tier(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    for fields in ({"refusal": REFUSAL}, {"tier": "ordinary", "refusal": REFUSAL}):
        with pytest.raises(ValueError), db.write() as tx:
            proposals.transition(tx, "sp-aaaaaaaa", "accept_refused", reason="refused_target",
                                 fields=fields)  # fmt: skip
    assert state_of(db, "sp-aaaaaaaa") == "ready"


def _assert_permanent_corrupt(exc: pytest.ExceptionInfo[CliError]) -> None:
    assert exc.value.exit_code == 12
    assert exc.value.details["reason"] == "store_unwritable"
    assert exc.value.details["retryable"] is False
    schemacheck.assert_valid(exc.value.envelope(), "cli/error.json")


def test_corrupt_row_is_not_retryable_on_lookup(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "bogus", target="/t/a.md")
    with pytest.raises(CliError) as exc:
        proposals.lookup(db, RETRO, "c1", target=None, resolved=None, again=False)
    _assert_permanent_corrupt(exc)


def test_corrupt_row_is_not_retryable_on_reject(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready; DROP TABLE proposals--")
    with pytest.raises(CliError) as exc:
        _fire(db, "sp-aaaaaaaa", "reject")
    _assert_permanent_corrupt(exc)


def test_corrupt_stored_id_is_not_retryable_on_prefix_resolution(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready", target=A)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET id = 'sp-aaaa!!!!'")
    with pytest.raises(CliError) as exc:
        proposals.resolve_ref(db.conn, "sp-aaaa")
    _assert_permanent_corrupt(exc)


def test_corrupt_candidate_json_is_not_retryable_on_output(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready", target=A)
    with db.write() as tx:
        tx.execute("UPDATE proposals SET candidate = 'not json'")
    with pytest.raises(CliError) as exc:
        proposals.to_object(proposals.get(db.conn, "sp-aaaaaaaa"))  # type: ignore[arg-type]
    _assert_permanent_corrupt(exc)


# --- runs (issue #26) --------------------------------------------------------------------------

SID = "cs-abcdefgh"
TOKEN = "t" * 24


def run_rows(db: store.Store) -> list[tuple[Any, ...]]:
    return db.conn.execute(
        "SELECT proposal_id, run_number, kind, run_token, csession_id, state, outcome, end_reason,"
        " artifact_sha256 FROM runs ORDER BY run_number"
    ).fetchall()


def test_record_run_stores_the_session_and_the_open_row_together(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    with db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="draft", run=1, run_token=TOKEN, csession_id=SID, lease=lease
        )
    got = db.conn.execute("SELECT csession_id, runs, state FROM proposals").fetchone()
    assert tuple(got) == (SID, 1, "drafting")
    assert run_rows(db) == [("sp-aaaaaaaa", 1, "draft", TOKEN, SID, "open", None, None, None)]


def test_record_run_is_fenced_on_the_lease_and_writes_nothing_without_it(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    stale = leases.Lease(
        lease.object_id, "0" * 32, lease.holder_pid, lease.holder_start, lease.expires_at
    )
    with pytest.raises(CliError) as exc, db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="draft", run=1, run_token=TOKEN, csession_id=SID, lease=stale
        )
    assert reason(exc) == "already_running"
    assert run_rows(db) == []
    assert db.conn.execute("SELECT csession_id, runs FROM proposals").fetchone()[0] is None


@pytest.mark.parametrize(
    "bad",
    [{"kind": "other"}, {"run": 0}, {"run": 1001}, {"run": True}, {"csession_id": "cs-x"},
     {"csession_id": SID + "\n"}, {"run_token": "short"}, {"run_token": "x" * 24 + "\n"}],
)  # fmt: skip
def test_record_run_refuses_bad_values_before_writing(db: store.Store, bad: dict[str, Any]) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    args: dict[str, Any] = {"kind": "draft", "run": 1, "run_token": TOKEN, "csession_id": SID}
    with pytest.raises(ValueError), db.write() as tx:
        proposals.record_run(tx, "sp-aaaaaaaa", **{**args, **bad}, lease=lease)
    assert run_rows(db) == []


def test_a_draft_run_needs_drafting_and_an_edit_run_needs_an_open_state(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    with pytest.raises(CliError) as exc, db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="draft", run=1, run_token=TOKEN, csession_id=SID, lease=lease
        )
    assert reason(exc) == "not_ready"
    db.conn.execute("UPDATE proposals SET csession_id = ?, runs = 1", (SID,))
    with db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="edit", run=2, run_token=TOKEN, csession_id=SID, lease=lease
        )
    assert db.conn.execute("SELECT runs FROM proposals").fetchone()[0] == 2
    other = "cs-bcdefghi"
    with pytest.raises(ValueError), db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="edit", run=3, run_token=TOKEN, csession_id=other, lease=lease
        )


def test_a_run_is_recorded_once(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    args: dict[str, Any] = {"kind": "draft", "run": 1, "run_token": TOKEN, "csession_id": SID}
    with db.write() as tx:
        proposals.record_run(tx, "sp-aaaaaaaa", **args, lease=lease)
    with pytest.raises(ValueError), db.write() as tx:
        proposals.record_run(tx, "sp-aaaaaaaa", **args, lease=lease)


def test_close_run_closes_only_an_open_row_with_closed_names(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "drafting")
    lease = leases.acquire(db, "sp-aaaaaaaa")
    with db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="draft", run=1, run_token=TOKEN, csession_id=SID, lease=lease
        )
        proposals.close_run(tx, "sp-aaaaaaaa", 1, state="exited", outcome="done",
                            end_reason="normal", artifact_sha256="a" * 64)  # fmt: skip
        proposals.close_run(tx, "sp-aaaaaaaa", 1, state="killed", outcome="killed",
                            end_reason="stopped")  # fmt: skip
    assert run_rows(db)[0][5:] == ("exited", "done", "normal", "a" * 64)
    with pytest.raises(ValueError), db.write() as tx:
        proposals.close_run(tx, "sp-aaaaaaaa", 1, state="exited", outcome="done",
                            end_reason="normal", artifact_sha256="nope")  # fmt: skip


def test_unrecord_run_takes_an_edit_run_back(db: store.Store) -> None:
    raw(db, "sp-aaaaaaaa", "ready")
    db.conn.execute("UPDATE proposals SET csession_id = ?, runs = 1", (SID,))
    lease = leases.acquire(db, "sp-aaaaaaaa")
    with db.write() as tx:
        proposals.record_run(
            tx, "sp-aaaaaaaa", kind="edit", run=2, run_token=TOKEN, csession_id=SID, lease=lease
        )
    with db.write() as tx:
        proposals.unrecord_run(tx, "sp-aaaaaaaa", 2, lease=lease)
    assert db.conn.execute("SELECT runs FROM proposals").fetchone()[0] == 1
    assert run_rows(db) == []
    with pytest.raises(ValueError), db.write() as tx:
        proposals.unrecord_run(tx, "sp-aaaaaaaa", 1, lease=lease)
