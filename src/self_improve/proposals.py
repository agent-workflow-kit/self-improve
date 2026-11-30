"""Proposal rows and their lifecycle: the transitions table, dedupe, ``--again`` and retention.

The state machine in one place:

* ``EVENTS`` is the transitions table (interface.md, Proposal lifecycle) as data. Every state
  change of an existing row goes through ``transition``, which is one compare-and-set on the
  current state (``store.cas_proposal``). Nothing else in the code base writes ``state``.
* A *holder* event is written by the process that holds the proposal's lease and is fenced on the
  lease token. A *free* event (reject, supersede, expire, resolve) is written without the lease
  and is refused while the proposal has a live lease or an ``applies`` row (exit 20
  ``already_running``). An *either* event (the accept-step outcomes stale, refused and failed) is
  written lease-free before the lease is taken (steps 4 to 6) or with the lease (step 12 re-run).
  The liveness rule is the single ``store.lease_is_live``.
* Rows are created by ``propose`` (and ``adopt_resolved``), inside one ``BEGIN IMMEDIATE`` that
  repeats the dedupe lookup, reserves the slot, takes the lease and inserts, so two concurrent
  callers for one candidate cannot both create a live row. The ``dedupe_key`` index is plain.

Every SQL statement is built from fixed fragments with bound values. Errors never carry stored
text: a state outside the closed set is a corrupt store (exit 12), not something to echo.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from . import gateway, idgrammar, leases
from .errors import STORED_FAILED_REASONS, CliError
from .leases import Lease
from .store import Store, cas_proposal, format_ts

STATES = idgrammar.STATES
TERMINAL = frozenset({"refused", "rejected", "undone", "failed", "stale"})
"""``finished_at`` is set on entry. ``applied`` keeps it null until ``undone``."""
OPEN_STATES = ("unresolved", "ready", "no_change")
"""The states ``retention.open`` expires."""
CLOSED_STATES = ("refused", "rejected", "failed", "stale", "undone")
"""Removed ``retention.proposals`` after ``finished_at``; ``applied`` has its own window."""
REFUSED_REASONS = ("refused_target", "plugin_cache")
REJECTED_REASONS = ("user", "superseded", "expired")
DRAFT_FAILED_REASONS = tuple(r for r in STORED_FAILED_REASONS if r != "write_failed")
"""``write_failed`` is a write (accept); every other stored reason can end a draft."""
TIERS = ("ordinary", "sensitive", "refused")
SOURCES = ("flag", "config", "resolve")
OUTCOMES = ("edit", "no_change")
_ALL_REASONS = (*STORED_FAILED_REASONS, *REFUSED_REASONS, *REJECTED_REASONS)
_REJECTABLE = ("unresolved", "ready", "no_change", "failed", "stale")
_SUPERSEDABLE = _REJECTABLE

Writer = Literal["holder", "free", "either"]


@dataclass(frozen=True)
class Event:
    """One row family of the transitions table."""

    name: str
    sources: tuple[str, ...]
    to: str
    reasons: tuple[str, ...] = ()
    """Allowed ``reason`` values; empty means the reason must be null. Several mean required."""
    writer: Writer = "holder"
    sets_target: bool = False
    """The event stores the target (and so moves the dedupe key)."""
    adds: frozenset[str] = frozenset()
    """Columns the event may set besides the payload columns."""


_REVISE_ADDS = frozenset({"tier", "context_warnings"})
"""An edit run restages the live target: it refreshes the tier and the context warnings."""

_EVENT_LIST: tuple[Event, ...] = (
    # drafting (the row exists, a lease holds it)
    Event("start_draft", ("unresolved",), "drafting", sets_target=True),
    Event("resolve_refused", ("unresolved",), "refused", REFUSED_REASONS, "free", True),
    Event("resolve_superseded", ("unresolved",), "rejected", ("superseded",), "free"),
    Event("draft_ready", ("drafting",), "ready"),
    Event("draft_no_change", ("drafting",), "no_change"),
    Event("draft_failed", ("drafting",), "failed", DRAFT_FAILED_REASONS),
    Event("draft_stale", ("drafting",), "stale"),
    # accept and undo (the caller holds the proposal's lease for the apply)
    Event("accept_applied", ("ready",), "applied"),
    Event("accept_stale", ("ready",), "stale", writer="either"),
    Event(
        "accept_refused",
        ("ready",),
        "refused",
        ("refused_target",),
        "either",
        adds=frozenset({"tier", "refusal"}),
    ),
    Event("accept_failed", ("ready",), "failed", ("invalid_edit", "write_failed"), "either"),
    Event("undo_done", ("applied",), "undone"),
    # edit (a revision run holds the lease)
    Event("revise_ready", ("ready", "no_change"), "ready", adds=_REVISE_ADDS),
    Event("revise_no_change", ("ready", "no_change"), "no_change", adds=_REVISE_ADDS),
    Event("revise_stale", ("ready", "no_change"), "stale", adds=_REVISE_ADDS),
    # writers without the lease
    Event("reject", _REJECTABLE, "rejected", ("user",), "free"),
    Event("supersede", _SUPERSEDABLE, "rejected", ("superseded",), "free"),
    Event("expire", OPEN_STATES, "rejected", ("expired",), "free"),
)
EVENTS: Mapping[str, Event] = {e.name: e for e in _EVENT_LIST}
"""The allowed transitions of existing rows; creation is ``CREATIONS``."""
CREATIONS: Mapping[str, tuple[str, ...]] = {
    "unresolved": (),
    "refused": REFUSED_REASONS,
    "drafting": (),
}
"""States a row may be created in (from ``none``) and their allowed reasons."""

if len(EVENTS) != len(_EVENT_LIST):  # pragma: no cover - a table authoring error
    raise RuntimeError("duplicate event name")

PROMOTING = ("draft_ready", "revise_ready")
"""Events that bring an ``--again`` row to ``ready``: they run the promotion."""

# Columns a caller may set with an event, besides what the event itself sets.
_PAYLOAD_COLUMNS = frozenset(
    {
        "revision", "runs", "outcome", "rationale", "replacements", "plan_sha256", "pre_sha256",
        "post_sha256", "csession_id", "cost_usd", "num_turns", "target_sha256", "target_size",
    }
)  # fmt: skip
_TARGET_COLUMNS = frozenset({"target_path", "tier", "source", "context_paths", "refusal"})
_JSON_COLUMNS = frozenset({"replacements", "context_paths", "refusal"})

COLUMNS = (
    "id", "retro_id", "retro_key", "candidate_id", "candidate", "dedupe_key", "state", "reason",
    "refusal", "last_revision_error", "target_path", "context_paths", "tier", "target_sha256",
    "target_size", "pre_sha256", "post_sha256", "source", "revision", "runs", "outcome",
    "rationale", "replacements", "plan_sha256", "labels", "csession_id", "cost_usd", "num_turns",
    "created_at", "updated_at", "drafted_at", "applied_at", "undone_at", "finished_at", "again",
    "context_warnings",
)  # fmt: skip
_SELECT = "SELECT " + ", ".join(COLUMNS) + " FROM proposals"
_NEWEST = " ORDER BY created_at DESC, id DESC LIMIT 1"
"""'Newest' is the greatest ``created_at``, ties broken by the greater id (a fixed total order)."""

_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
_ID_TRIES = 8
_LABEL_MAX = 64


def corrupt() -> CliError:
    """A stored row outside the closed sets: permanent exit 12, fixed text, nothing echoed."""
    return CliError(
        "failed.store_unwritable", "The state store holds an unrecognized row.", retryable=False
    )


def dedupe_key(retro_id: str, candidate_id: str, target_path: str | None) -> str:
    """``(retro_id, candidate_id, target_path or null)`` as unambiguous text (JSON array)."""
    return json.dumps([retro_id, candidate_id, target_path], separators=(",", ":"))


def new_id() -> str:
    return "sp-" + "".join(secrets.choice(_ID_ALPHABET) for _ in range(8))


def _marks(count: int) -> str:
    return ", ".join("?" for _ in range(count))


_SHA = re.compile(r"[0-9a-f]{64}")
_PATH = re.compile(r"/[^\x00]{0,4095}")
_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z")
_RULE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SESSION = re.compile(r"s([1-9][0-9]{0,1}|[1-4][0-9]{2}|500)")
_FINDING = re.compile(r"f([1-9]|[1-4][0-9]|50)")
_TARGET_CLASSES = ("skill", "instructions_file", "config", "permission_profile", "workflow")
_MAX_SECONDS = 100 * 365 * 86400
"""Retention windows above this are a caller bug (and would overflow the clock arithmetic)."""


def _text(value: object, what: str) -> str:
    """``value`` is a string that encodes as UTF-8 (a lone surrogate would fail in SQLite)."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{what} is not valid UTF-8") from None
    return value


def _path(value: object, what: str) -> str:
    if _PATH.fullmatch(_text(value, what)) is None:
        raise ValueError(f"{what} must be an absolute path")
    return str(value)


def _sha(value: object, what: str) -> None:
    if value is not None and (
        not isinstance(value, str) or idgrammar.SHA256_RE.fullmatch(value) is None
    ):
        raise ValueError(f"{what} must be a lowercase hex SHA-256")


def _seconds(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_SECONDS:
        raise ValueError(f"{what} must be an integer number of seconds in [0, {_MAX_SECONDS}]")
    return value


def check_refusal(value: object) -> dict[str, Any]:
    """A ``refusal`` object of ``schemas/defs.json`` (the closed key set, bounded strings)."""
    if not isinstance(value, Mapping) or set(value) != {"rule", "plugin", "version", "source"}:
        raise ValueError("a refusal is an object with rule, plugin, version and source")
    rule = value["rule"]
    if not isinstance(rule, str) or _RULE.fullmatch(rule) is None:
        raise ValueError("bad refusal rule")
    for key, cap in (("plugin", 128), ("version", 128), ("source", 512)):
        item = value[key]
        if item is not None and (not 1 <= len(_text(item, key)) <= cap):
            raise ValueError(f"bad refusal {key}")
    return dict(value)


def check_candidate(candidate: object) -> None:
    """``schemas/defs.json#/$defs/candidate_snapshot``, by hand (no runtime schema library)."""
    keys = {"target_class", "target_hint", "proposal", "findings", "risk", "sessions"}
    if not isinstance(candidate, Mapping) or set(candidate) != keys:
        raise ValueError("bad candidate snapshot")
    if candidate["target_class"] not in _TARGET_CLASSES or candidate["risk"] not in RISKS:
        raise ValueError("bad candidate snapshot")
    for key, cap in (("target_hint", 200), ("proposal", 1500)):
        if not 1 <= len(_text(candidate[key], key)) <= cap:
            raise ValueError("bad candidate snapshot")
    findings = candidate["findings"]
    if not isinstance(findings, list) or not 1 <= len(findings) <= 50:
        raise ValueError("bad candidate snapshot")
    for f in findings:
        if not isinstance(f, Mapping) or set(f) != {"id", "title", "detail"}:
            raise ValueError("bad candidate snapshot")
        if not isinstance(f["id"], str) or _FINDING.fullmatch(f["id"]) is None:
            raise ValueError("bad candidate snapshot")
        for key, cap in (("title", 120), ("detail", 1500)):
            if f[key] is not None and not 1 <= len(_text(f[key], key)) <= cap:
                raise ValueError("bad candidate snapshot")
    sessions = candidate["sessions"]
    if (
        not isinstance(sessions, list)
        or len(sessions) > 500
        or len(set(map(str, sessions))) != len(sessions)
    ):
        raise ValueError("bad candidate snapshot")
    for ref in sessions:
        if not isinstance(ref, str) or _SESSION.fullmatch(ref) is None:
            raise ValueError("bad candidate snapshot")


RISKS = ("high", "medium")


def _check_columns(given: Mapping[str, object]) -> None:
    """Closed sets and shapes of the columns a caller may hand to a transition.

    Text that cannot be encoded (a lone surrogate) raises ``ValueError`` here; the caller must
    validate model text before the transition.
    """
    for key, value in given.items():
        if isinstance(value, str):
            _text(value, key)
    if "tier" in given and given["tier"] not in TIERS:
        raise ValueError("bad tier")
    if "source" in given and given["source"] not in SOURCES:
        raise ValueError("bad source")
    if "outcome" in given and given["outcome"] is not None and given["outcome"] not in OUTCOMES:
        raise ValueError("bad outcome")
    for key in ("target_sha256", "pre_sha256", "post_sha256", "plan_sha256"):
        if key in given:
            _sha(given[key], key)
    if "target_path" in given:
        _path(given["target_path"], "target_path")
    if "context_paths" in given and given["context_paths"] is not None:
        paths = given["context_paths"]
        if not isinstance(paths, (list, tuple)) or len(paths) > 4:
            raise ValueError("at most 4 context paths")
        for item in paths:
            _path(item, "context path")


# --- Rows -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Proposal:
    """A stored row, validated on load (a state outside ``STATES`` never gets here)."""

    data: Mapping[str, Any]

    @property
    def id(self) -> str:
        return str(self.data["id"])

    @property
    def state(self) -> str:
        return str(self.data["state"])

    @property
    def target_path(self) -> str | None:
        value = self.data["target_path"]
        return None if value is None else str(value)

    @property
    def again(self) -> bool:
        return bool(self.data["again"])


def _row_is_clean(data: Mapping[str, Any]) -> bool:
    """The closed sets and patterns of ``schemas/defs.json`` hold for the stored columns."""

    def member(column: str, allowed: Sequence[str]) -> bool:
        return data[column] is None or data[column] in allowed

    def pattern(column: str, regex: re.Pattern[str], *, required: bool = False) -> bool:
        value = data[column]
        if value is None:
            return not required
        return isinstance(value, str) and regex.fullmatch(value) is not None

    return (
        member("reason", _ALL_REASONS)
        and member("tier", TIERS)
        and member("source", SOURCES)
        and member("outcome", OUTCOMES)
        and all(pattern(c, _TS, required=c in ("created_at", "updated_at")) for c in _TS_COLUMNS)
        and all(
            pattern(c, _SHA) for c in ("target_sha256", "pre_sha256", "post_sha256", "plan_sha256")
        )
    )


_TS_COLUMNS = (
    "created_at", "updated_at", "drafted_at", "applied_at", "undone_at", "finished_at",
)  # fmt: skip


def _load(rows: Sequence[Sequence[Any]]) -> list[Proposal]:
    out = []
    for row in rows:
        data: dict[str, Any] = dict(zip(COLUMNS, row, strict=True))
        if (
            data["state"] not in STATES
            or idgrammar.PROPOSAL_ID_RE.fullmatch(str(data["id"])) is None
            or not _row_is_clean(data)
        ):
            raise corrupt()
        out.append(Proposal(data))
    return out


def get(conn: sqlite3.Connection, proposal_id: str) -> Proposal | None:
    rows = _load(conn.execute(_SELECT + " WHERE id = ?", (proposal_id,)).fetchall())
    return rows[0] if rows else None


def resolve_ref(conn: sqlite3.Connection, ref: str) -> str:
    """A full id or a prefix of at least 4 characters after ``sp-`` to one stored id.

    Exit 2 for a malformed ref, 10 for none, 21 for several (at most 20 ids, sorted).
    """
    if idgrammar.PROPOSAL_PREFIX_RE.fullmatch(ref) is None:
        raise idgrammar.usage("PROPOSAL_ID")
    found = conn.execute(
        "SELECT id FROM proposals WHERE substr(id, 1, ?) = ? ORDER BY id LIMIT 21",
        (len(ref), ref),
    ).fetchall()
    known = [str(r[0]) for r in found]
    if any(idgrammar.PROPOSAL_ID_RE.fullmatch(i) is None for i in known):
        raise corrupt()  # a stored id outside the grammar: never filtered away, never echoed
    return idgrammar.resolve_proposal_ref(ref, known)


def _newest_by_key(conn: sqlite3.Connection, key: str) -> Proposal | None:
    rows = _load(conn.execute(_SELECT + " WHERE dedupe_key = ?" + _NEWEST, (key,)).fetchall())
    return rows[0] if rows else None


def _newest_of(
    conn: sqlite3.Connection, retro_id: str, cid: str, *, with_target: bool
) -> Proposal | None:
    sql = _SELECT + " WHERE retro_id = ? AND candidate_id = ?"
    if with_target:
        sql += " AND target_path IS NOT NULL"
    rows = _load(conn.execute(sql + _NEWEST, (retro_id, cid)).fetchall())
    return rows[0] if rows else None


def _newest_unresolved(conn: sqlite3.Connection, retro_id: str, cid: str) -> Proposal | None:
    key = dedupe_key(retro_id, cid, None)
    sql = _SELECT + " WHERE dedupe_key = ? AND state = 'unresolved'" + _NEWEST
    rows = _load(conn.execute(sql, (key,)).fetchall())
    return rows[0] if rows else None


def _live(conn: sqlite3.Connection, p: Proposal, now: datetime) -> bool:
    return p.state == "drafting" and leases.is_live_in(conn, p.id, now)


def _any_live(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    rows = _load(
        conn.execute(_SELECT + " WHERE dedupe_key = ? AND state = 'drafting'", (key,)).fetchall()
    )
    return any(_live(conn, p, now) for p in rows)


# --- Lookup (the normative pseudocode) --------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """What the lookup decided; ``kind`` says what the caller does next."""

    kind: Literal["existing", "create", "adopt"]
    proposal: Proposal | None = None
    """``existing``: the row to return (exit 0, no model run). ``adopt``: the unresolved row
    that moves to the target's key and is drafted."""
    target: str | None = None
    """``create`` and ``adopt``: the target the new or adopted row gets (``None``: unresolved)."""
    again: bool = False
    reject_unresolved: Proposal | None = None
    """``resolve`` found an existing proposal for the key: this unresolved row is superseded."""


def decide(
    conn: sqlite3.Connection,
    retro_id: str,
    candidate_id: str,
    *,
    target: str | None,
    resolved: str | None,
    again: bool,
    now: datetime | None = None,
) -> Decision:
    """``lookup(cand, T, again)`` of interface.md, read-only.

    ``target`` is ``--target``; ``resolved`` is the target found through the ``targets`` config
    (``None`` when none or several matched), which the caller computes before the transaction so
    no file is read inside it. Raises exit 20 ``already_running`` for a live ``drafting`` match.
    """
    when = now or gateway.now()
    if not again:
        if target is not None:
            p = _newest_by_key(conn, dedupe_key(retro_id, candidate_id, target))
        else:
            p = _newest_of(conn, retro_id, candidate_id, with_target=False)
        if p is not None:
            if _live(conn, p, when):
                raise CliError("refused.already_running")
            return Decision("existing", p)
        if target is not None:
            u = _newest_unresolved(conn, retro_id, candidate_id)
            if u is not None:
                return Decision("adopt", u, target)
        return Decision("create", target=target if target is not None else resolved)
    chosen = target
    if chosen is None:
        newest = _newest_of(conn, retro_id, candidate_id, with_target=True)
        chosen = newest.target_path if newest is not None else resolved
    if chosen is None:
        u = _newest_unresolved(conn, retro_id, candidate_id)
        if u is not None:
            return Decision("existing", u)
        return Decision("create", target=None, again=True)
    if _any_live(conn, dedupe_key(retro_id, candidate_id, chosen), when):
        raise CliError("refused.already_running")
    return Decision("create", target=chosen, again=True)


def decide_resolve(
    conn: sqlite3.Connection, unresolved: Proposal, target: str, *, now: datetime | None = None
) -> Decision:
    """``resolve(U, T)``: an existing proposal for the key wins and ``U`` is superseded."""
    when = now or gateway.now()
    rid, cid = str(unresolved.data["retro_id"]), str(unresolved.data["candidate_id"])
    p = _newest_by_key(conn, dedupe_key(rid, cid, target))
    if p is None:
        return Decision("adopt", unresolved, target)
    if _live(conn, p, when):
        raise CliError("refused.already_running")
    return Decision("existing", p, reject_unresolved=unresolved)


def lookup(
    db: Store,
    retro_id: str,
    candidate_id: str,
    *,
    target: str | None,
    resolved: str | None,
    again: bool,
) -> Decision:
    """The read-only lookup before the insert (Order of checks step 5)."""
    with db.read() as conn:
        return decide(conn, retro_id, candidate_id, target=target, resolved=resolved, again=again)


# --- Transitions ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Transitioned:
    proposal_id: str
    state: str
    superseded: tuple[str, ...] = ()
    """Ids rejected as ``superseded`` by this write (``draft_ready`` of an ``--again`` row)."""


def _json_value(column: str, value: object) -> object:
    if column not in _JSON_COLUMNS or value is None:
        return value
    if isinstance(value, (str, bytes)):
        raise ValueError(f"{column} takes a list or an object, not text")
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


CONTEXT_WARNING_NAMES = ("context_truncated", "context_skipped")
"""The only names ``context_warnings`` may hold (``schemas/defs.json`` ``warning``)."""


def context_warnings_json(names: Sequence[str]) -> str:
    """The stored form of context warning ``names``: a JSON array of the closed names."""
    if set(names) - set(CONTEXT_WARNING_NAMES):
        raise ValueError("unknown context warning")
    return json.dumps([n for n in CONTEXT_WARNING_NAMES if n in set(names)], separators=(",", ":"))


def set_context_warnings(
    tx: sqlite3.Connection, proposal_id: str, names: Sequence[str], *, lease: Lease
) -> None:
    """Record which context warnings the last staged run had (a JSON array of closed names).

    Not a state change: a row in ``drafting`` (first draft) or ``ready`` / ``no_change`` (an edit
    run) keeps its state, fenced on the holder's ``lease``. ``show`` reads the names back.
    """
    if lease.object_id != proposal_id:
        raise ValueError("the lease is for another object")
    cas_proposal(
        tx,
        proposal_id,
        expected=("drafting", "ready", "no_change"),
        values={"context_warnings": context_warnings_json(names)},
        lease=lease,
    )


def stored_context_warnings(p: Proposal) -> tuple[str, ...]:
    """The closed names stored by ``set_context_warnings``; a damaged value is a corrupt store."""
    raw = p.data["context_warnings"]
    if raw is None:
        return ()
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        raise corrupt() from None
    if (
        not isinstance(value, list)
        or not all(isinstance(n, str) for n in value)
        or not set(value) <= set(CONTEXT_WARNING_NAMES)
    ):
        raise corrupt()
    return tuple(n for n in CONTEXT_WARNING_NAMES if n in value)


def transition(
    tx: sqlite3.Connection,
    proposal_id: str,
    event: str,
    *,
    lease: Lease | None = None,
    reason: str | None = None,
    fields: Mapping[str, object] | None = None,
    now: datetime | None = None,
) -> Transitioned:
    """The only way a stored proposal changes state: ``event`` by compare-and-set.

    ``tx`` is the connection inside ``Store.write()``. A holder event needs the proposal's
    ``lease`` (the write is fenced on its token); a free event takes none and is refused while
    the proposal has a live lease or an ``applies`` row. A row not in one of the event's source
    states exits 20 ``not_ready`` (``details.state``, ``details.expected``) and is not touched.
    ``fields`` are payload columns (``revision``, ``outcome``, ``post_sha256``, ...); the state,
    the reason, the timestamps and the dedupe key are set only here. Programmer errors (an
    unknown event, a wrong lease argument, a reason outside the event's closed set, a column
    not allowed for the event) raise ``ValueError`` before anything is written. Text columns
    that cannot be encoded (a lone surrogate) are rejected the same way, so the caller must
    validate model text first (as ``artifact_invalid``) before it calls this.
    """
    spec = EVENTS.get(event)
    if spec is None:
        raise ValueError("unknown event")
    if spec.writer == "holder" and lease is None:
        raise ValueError("a holder event needs the proposal's lease")
    if spec.writer == "free" and lease is not None:
        raise ValueError("a free event is written without the lease")
    if lease is not None and lease.object_id != proposal_id:
        raise ValueError("the lease is for another object")
    if spec.reasons:
        if reason not in spec.reasons:
            raise ValueError("reason outside the event's closed set")
    elif reason is not None:
        raise ValueError("this event takes no reason")
    given = dict(fields or {})
    allowed = _PAYLOAD_COLUMNS | (_TARGET_COLUMNS if spec.sets_target else frozenset()) | spec.adds
    if not set(given) <= allowed:
        raise ValueError("column not allowed for this event")
    _check_columns(given)
    if spec.to != "ready" and given.get("plan_sha256") is not None:
        raise ValueError("plan_sha256 belongs to a ready proposal only")
    if event == "accept_refused" and given.get("tier") != "refused":
        raise ValueError("accept_refused sets tier to refused")
    if spec.to == "refused":
        given["refusal"] = check_refusal(given.get("refusal"))
    if spec.sets_target and (
        not isinstance(given.get("target_path"), str) or not given["target_path"]
    ):
        raise ValueError("this event needs target_path")
    when = now or gateway.now()
    stamp = format_ts(when)
    values: dict[str, Any] = {
        "state": spec.to,
        "reason": reason,
        "updated_at": stamp,
        "last_revision_error": None,
    }
    values.update({k: _json_value(k, v) for k, v in given.items()})
    if spec.to != "ready":
        values["plan_sha256"] = None  # the schema allows a plan hash only on a ready proposal
    if spec.to in TERMINAL:
        values["finished_at"] = stamp
    if spec.to == "applied":
        values["applied_at"] = stamp
    if spec.to == "undone":
        values["undone_at"] = stamp
    if event in ("draft_ready", "draft_no_change"):
        values["drafted_at"] = stamp
    if spec.sets_target:
        row = tx.execute(
            "SELECT retro_id, candidate_id FROM proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        if row is None:
            raise CliError("not_found")
        values["dedupe_key"] = dedupe_key(row[0], row[1], str(given["target_path"]))
    cas_proposal(
        tx,
        proposal_id,
        expected=spec.sources,
        values=values,
        lease_free=lease is None,
        lease=lease,
        now=when,
    )
    superseded = _promote(tx, proposal_id, when) if event in PROMOTING else ()
    return Transitioned(proposal_id, spec.to, superseded)


def _promote(tx: sqlite3.Connection, proposal_id: str, when: datetime) -> tuple[str, ...]:
    """Promotion of an ``--again`` row to ``ready``, in the transaction of the state write.

    Runs when the row reaches ``ready`` by a draft or by an edit (``PROMOTING``). Supersedes the
    OLDER (``created_at``, then id, as in the newest tie-break) same-key rows and the candidate's
    ``unresolved`` rows in an open or failed state, never a newer one, skipping
    any with a live lease or an ``applies`` row. (Reaching ``no_change`` never calls it.)
    """
    row = tx.execute(
        "SELECT retro_id, candidate_id, target_path, again, created_at FROM proposals WHERE id = ?",
        (proposal_id,),
    ).fetchone()
    if row is None or not row[3]:
        return ()
    keys = (dedupe_key(row[0], row[1], row[2]), dedupe_key(row[0], row[1], None))
    found = tx.execute(
        "SELECT id FROM proposals WHERE dedupe_key IN (?, ?) AND state IN ("
        + _marks(len(_SUPERSEDABLE))
        + ") AND (created_at < ? OR (created_at = ? AND id < ?)) ORDER BY id",
        (*keys, *_SUPERSEDABLE, row[4], row[4], proposal_id),
    ).fetchall()
    done = []
    for (qid,) in found:
        try:
            transition(tx, qid, "supersede", reason="superseded", now=when)
        except CliError as exc:
            if exc.details.get("reason") != "already_running":
                raise
            continue  # a live lease or an apply in progress: skipped, rejected by hand later
        done.append(qid)
    return tuple(done)


def note_revision_error(
    tx: sqlite3.Connection,
    proposal_id: str,
    error: Mapping[str, object],
    *,
    lease: Lease,
    now: datetime | None = None,
) -> None:
    """Record a failed edit run on a ``ready`` or ``no_change`` row; the state is unchanged."""
    if lease.object_id != proposal_id:
        raise ValueError("the lease is for another object")
    when = now or gateway.now()
    cas_proposal(
        tx,
        proposal_id,
        expected=("ready", "no_change"),
        values={
            "last_revision_error": json.dumps(error, separators=(",", ":"), sort_keys=True),
            "updated_at": format_ts(when),
        },
        lease=lease,
        now=when,
    )


# --- Runs (issue #26) -------------------------------------------------------------------------

RUN_OPEN = "open"
"""The ``runs.state`` of a run that was recorded and not yet closed. A closed run holds
claude-session's final state (``exited``, ``killed``, ...); recovery (issue #28) closes open rows
and the ``edit`` command (issue #32) validates a finished one."""
RUN_KINDS = ("draft", "edit")
_SESSION_ID = re.compile(r"cs-[a-z2-7]{8}")
_RUN_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}")


def record_run(
    tx: sqlite3.Connection,
    proposal_id: str,
    *,
    kind: str,
    run: int,
    run_token: str,
    csession_id: str,
    lease: Lease,
    target_sha256: str | None = None,
) -> None:
    """Store the session id and the run on the proposal and insert the open ``runs`` row, in one
    transaction, fenced on the holder's lease. ``target_sha256`` is the hash of the target bytes
    the run staged: recovery of a finished run needs it (issue #28).

    A first draft (``kind="draft"``) needs the row in ``drafting`` and sets ``csession_id``; an
    edit needs ``ready`` or ``no_change`` and the same stored session. ``runs`` becomes ``run``
    (the number claude-session allocated or will allocate). The state does not change.
    """
    if kind not in RUN_KINDS:
        raise ValueError("bad run kind")
    if lease.object_id != proposal_id:
        raise ValueError("the lease is for another object")
    if _SESSION_ID.fullmatch(csession_id) is None or _RUN_TOKEN.fullmatch(run_token) is None:
        raise ValueError("bad session id or run token")
    if not isinstance(run, int) or isinstance(run, bool) or not 1 <= run <= 1000:
        raise ValueError("bad run number")
    if target_sha256 is not None:
        _sha(target_sha256, "target_sha256")
    expected = ("drafting",) if kind == "draft" else ("ready", "no_change")
    values: dict[str, Any] = {"runs": run}
    if kind == "draft":
        values["csession_id"] = csession_id
    else:
        row = tx.execute(
            "SELECT csession_id FROM proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        if row is not None and row[0] != csession_id:
            raise ValueError("an edit run belongs to the stored session")
    cas_proposal(tx, proposal_id, expected=expected, values=values, lease=lease)
    try:
        tx.execute(
            "INSERT INTO runs (proposal_id, run_number, kind, run_token, csession_id, state,"
            " target_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (proposal_id, run, kind, run_token, csession_id, RUN_OPEN, target_sha256),
        )
    except sqlite3.IntegrityError:
        raise ValueError("this run is already recorded") from None


def close_run(
    tx: sqlite3.Connection,
    proposal_id: str,
    run: int,
    *,
    state: str,
    outcome: str | None,
    end_reason: str | None,
    artifact_sha256: str | None = None,
) -> None:
    """Close the open ``runs`` row with claude-session's final state, outcome and end reason
    (closed names only; nothing a session wrote)."""
    if artifact_sha256 is not None:
        _sha(artifact_sha256, "artifact_sha256")
    tx.execute(
        "UPDATE runs SET state = ?, outcome = ?, end_reason = ?, artifact_sha256 = ?"
        " WHERE proposal_id = ? AND run_number = ? AND state = ?",
        (state, outcome, end_reason, artifact_sha256, proposal_id, run, RUN_OPEN),
    )


def unrecord_run(tx: sqlite3.Connection, proposal_id: str, run: int, *, lease: Lease) -> None:
    """Undo ``record_run`` of an edit run that claude-session never allocated (a refusal before
    allocation): the row goes and ``runs`` is ``run - 1`` again. The state does not change."""
    if lease.object_id != proposal_id or run < 2:
        raise ValueError("only an edit run can be unrecorded")
    cas_proposal(
        tx,
        proposal_id,
        expected=("ready", "no_change"),
        values={"runs": run - 1},
        lease=lease,
    )
    tx.execute(
        "DELETE FROM runs WHERE proposal_id = ? AND run_number = ? AND kind = 'edit'",
        (proposal_id, run),
    )


# --- Slots (the daily limit hook) -------------------------------------------------------------


@dataclass(frozen=True)
class SlotPolicy:
    """A draft slot to reserve with the row (``limits.drafts_per_day``; scan adds its own cap)."""

    source: Literal["manual", "scan"]
    daily_limit: int
    scan_daily_limit: int | None = None
    retro_id: str | None = None
    retro_cap: int | None = None
    """Scan only: ``scan.max_per_retro``, enforced where the slot is spent (a retro's total is
    ``scanned_retros.slots``)."""


class RetroSlotCap(CliError):
    """The per-retro scan cap is spent (a ``daily_limit`` refusal if it ever escapes)."""

    def __init__(self) -> None:
        super().__init__("refused.daily_limit")


def reserve_slot(
    tx: sqlite3.Connection, policy: SlotPolicy, *, now: datetime | None = None
) -> None:
    """Spend one slot of the UTC day or raise exit 20 ``daily_limit`` (no row, no change).

    A slot is never released. Called inside the transaction that inserts the row, or by the
    start of an edit run.
    """
    day = (now or gateway.now()).astimezone(UTC).strftime("%Y-%m-%d")
    total = tx.execute(
        "SELECT COALESCE(SUM(count), 0) FROM draft_slots WHERE day = ?", (day,)
    ).fetchone()[0]
    if total >= policy.daily_limit:
        raise CliError("refused.daily_limit")
    if policy.source == "scan" and policy.scan_daily_limit is not None:
        spent = tx.execute(
            "SELECT COALESCE(SUM(count), 0) FROM draft_slots WHERE day = ? AND source = 'scan'",
            (day,),
        ).fetchone()[0]
        if spent >= policy.scan_daily_limit:
            raise CliError("refused.daily_limit")
    if policy.retro_id is not None and policy.retro_cap is not None:
        stamp = format_ts(now or gateway.now())
        spent = tx.execute(
            "INSERT INTO scanned_retros (retro_id, complete, slots, failures, scanned_at) "
            "SELECT ?, 0, 1, 0, ? WHERE ? >= 1 "
            "ON CONFLICT (retro_id) DO UPDATE SET slots = slots + 1, "
            "scanned_at = excluded.scanned_at WHERE slots < ?",
            (policy.retro_id, stamp, policy.retro_cap, policy.retro_cap),
        ).rowcount
        if spent != 1:
            raise RetroSlotCap
    tx.execute(
        "INSERT INTO draft_slots (day, source, count) VALUES (?, ?, 1) "
        "ON CONFLICT (day, source) DO UPDATE SET count = count + 1",
        (day, policy.source),
    )


# --- Creation ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetInfo:
    """The checked target of a new or adopted row (Order of checks steps 6 and 7)."""

    path: str
    tier: Literal["ordinary", "sensitive", "refused"]
    source: Literal["flag", "config", "resolve"]
    sha256: str | None = None
    size: int | None = None
    context_paths: tuple[str, ...] = ()
    refused_reason: str | None = None
    """Set when the target is refused or failed a check: the row is stored ``refused``."""
    refusal: Mapping[str, object] | None = None


@dataclass(frozen=True)
class Proposed:
    kind: Literal["created", "adopted", "existing"]
    proposal: Proposal
    lease: Lease | None = None
    """The lease of a row now ``drafting``; the caller renews and releases it."""
    superseded_unresolved: str | None = None


def _clean_labels(labels: Sequence[str]) -> list[str]:
    out: list[str] = []
    for label in labels:
        if idgrammar.LABEL_RE.fullmatch(label) is None:
            raise ValueError("bad label")
        if label not in out:
            out.append(label)
    if len(out) > _LABEL_MAX:
        raise ValueError("too many labels")
    return out


def _check_info(info: TargetInfo) -> None:
    """Caller bugs in the checked target, before any write (``ValueError``)."""
    _path(info.path, "target path")
    if info.tier not in TIERS or info.source not in SOURCES:
        raise ValueError("bad tier or source")
    if info.refused_reason is not None and info.refused_reason not in REFUSED_REASONS:
        raise ValueError("bad refused reason")
    if (info.tier == "refused") != (info.refused_reason is not None):
        raise ValueError("tier refused and a refused reason go together")
    if info.refused_reason is not None:
        check_refusal(info.refusal)
    elif info.refusal is not None:
        raise ValueError("a refusal needs a refused reason")
    _sha(info.sha256, "target sha256")
    if info.size is not None and (
        isinstance(info.size, bool)
        or not isinstance(info.size, int)
        or not 0 <= info.size <= 4294967296  # fmt: skip
    ):
        raise ValueError("bad target size")
    if len(info.context_paths) > 4:
        raise ValueError("at most 4 context paths")
    for item in info.context_paths:
        _path(item, "context path")


def _target_fields(info: TargetInfo) -> dict[str, object]:
    _check_info(info)
    return {
        "target_path": info.path,
        "tier": info.tier,
        "source": info.source,
        "context_paths": list(info.context_paths),
        "refusal": None if info.refusal is None else dict(info.refusal),
        "target_sha256": info.sha256,
        "target_size": info.size,
    }


def _is_id_collision(exc: sqlite3.IntegrityError) -> bool:
    return exc.sqlite_errorcode in (
        sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
        sqlite3.SQLITE_CONSTRAINT_UNIQUE,
    ) and "proposals.id" in str(exc)


def _insert(
    tx: sqlite3.Connection,
    *,
    retro_id: str,
    retro_key: str,
    candidate_id: str,
    candidate: Mapping[str, Any],
    labels: list[str],
    state: str,
    reason: str | None,
    again: bool,
    info: TargetInfo | None,
    now: datetime,
) -> str:
    stamp = format_ts(now)
    target_values = _target_fields(info) if info is not None else {}
    base: dict[str, Any] = {
        "retro_id": retro_id,
        "retro_key": retro_key,
        "candidate_id": candidate_id,
        "candidate": json.dumps(candidate, separators=(",", ":"), sort_keys=True),
        "dedupe_key": dedupe_key(retro_id, candidate_id, info.path if info else None),
        "state": state,
        "reason": reason,
        "labels": json.dumps(labels, separators=(",", ":")),
        "again": 1 if again else 0,
        "created_at": stamp,
        "updated_at": stamp,
        "finished_at": stamp if state in TERMINAL else None,
        **{k: _json_value(k, v) for k, v in target_values.items()},
    }
    columns = ["id", *base]
    sql = "INSERT INTO proposals (" + ", ".join(columns) + ") VALUES (" + _marks(len(columns)) + ")"
    for _ in range(_ID_TRIES):
        pid = new_id()
        try:
            tx.execute("SAVEPOINT insert_proposal")
            tx.execute(sql, [pid, *base.values()])
            tx.execute("RELEASE insert_proposal")
            return pid
        except sqlite3.IntegrityError as exc:
            if not _is_id_collision(exc):
                raise  # any other constraint is a caller bug: the transaction rolls back
            tx.execute("ROLLBACK TO insert_proposal")
            tx.execute("RELEASE insert_proposal")
    raise CliError("failed.store_unwritable", "No free proposal id.")


def _validate_target(decision: Decision, info: TargetInfo | None) -> None:
    wanted = decision.target
    if wanted != (info.path if info is not None else None):
        # Another process changed this candidate's rows between the lookup and the transaction:
        # it is working on it, so this call stops (retryable) instead of drafting the wrong key.
        raise CliError("refused.already_running")


def propose(
    db: Store,
    *,
    retro_id: str,
    retro_key: str,
    candidate_id: str,
    candidate: Mapping[str, Any],
    target: str | None,
    resolved: str | None,
    info: TargetInfo | None,
    again: bool = False,
    labels: Sequence[str] = (),
    slot: SlotPolicy | None = None,
) -> Proposed:
    """Create the proposal for one candidate, or return the existing one, atomically.

    ``info`` is the checked target the caller derived from ``target``/``resolved`` and the
    lookup; ``None`` means no target (an ``unresolved`` row, no slot, no lease). The dedupe
    lookup is repeated inside ``BEGIN IMMEDIATE``: a live ``drafting`` match exits 20
    ``already_running``, another match is returned untouched (``kind="existing"``). A row that
    will run a model (``drafting``) reserves ``slot`` (exit 20 ``daily_limit``, nothing written)
    and takes its lease in the same transaction. A refused target is stored ``refused`` (no
    lease, no slot). If the lookup now points at another target than ``info`` (a concurrent
    writer), the call exits 20 ``already_running`` without writing. A ``target`` without a
    matching ``info`` is a caller bug (``ValueError``), as is a ``drafting`` row without ``slot``.
    """
    if idgrammar.RETRO_ID_RE.fullmatch(retro_id) is None:
        raise ValueError("bad retro id")
    if idgrammar.CANDIDATE_RE.fullmatch(candidate_id) is None:
        raise ValueError("bad candidate id")
    if not isinstance(retro_key, str) or idgrammar.SHA256_RE.fullmatch(retro_key) is None:
        raise ValueError("bad retro key")
    check_candidate(candidate)
    if target is not None:
        _text(target, "target")
        if info is None or info.path != target:
            raise ValueError("a target needs the checked info of that same path")
    if resolved is not None:
        _text(resolved, "resolved target")
    if info is not None:
        _check_info(info)
    clean = _clean_labels(labels)
    with db.write() as tx:
        when = gateway.now()
        decision = decide(
            tx, retro_id, candidate_id, target=target, resolved=resolved, again=again, now=when
        )
        if decision.kind == "existing":
            assert decision.proposal is not None
            return Proposed("existing", decision.proposal)
        _validate_target(decision, info)
        if decision.kind == "adopt":
            assert decision.proposal is not None and info is not None
            return _adopt(tx, decision.proposal, info, slot, when, clean)
        refused = info is not None and info.refused_reason is not None
        runs_model = info is not None and not refused
        state = "refused" if refused else ("drafting" if runs_model else "unresolved")
        reason = info.refused_reason if info is not None and refused else None
        if runs_model:
            if slot is None:
                raise ValueError("a row that runs a model needs a slot policy")
            reserve_slot(tx, slot, now=when)
        pid = _insert_new(
            tx, retro_id, retro_key, candidate_id, candidate, clean, state, reason,
            decision.again, info, when,
        )  # fmt: skip
        lease = leases.acquire_in(tx, pid) if runs_model else None
        row = get(tx, pid)
        assert row is not None
        return Proposed("created", row, lease)


def _insert_new(
    tx: sqlite3.Connection,
    retro_id: str,
    retro_key: str,
    candidate_id: str,
    candidate: Mapping[str, Any],
    labels: list[str],
    state: str,
    reason: str | None,
    again: bool,
    info: TargetInfo | None,
    when: datetime,
) -> str:
    return _insert(
        tx, retro_id=retro_id, retro_key=retro_key, candidate_id=candidate_id,
        candidate=candidate, labels=labels, state=state, reason=reason, again=again, info=info,
        now=when,
    )  # fmt: skip


def _adopt(
    tx: sqlite3.Connection,
    unresolved: Proposal,
    info: TargetInfo,
    slot: SlotPolicy | None,
    when: datetime,
    labels: Sequence[str] = (),
) -> Proposed:
    """``U`` moves to the key of its target in this transaction and is drafted (or refused).

    ``labels`` (the caller's ``--label`` values, already checked) are merged into the row's
    labels in this transaction, deduplicated, at most 64 (else exit 2 ``--label``).
    """
    fields = _target_fields(info)
    if labels:
        merged = list(_json_column(unresolved.data["labels"], list))
        merged += [label for label in labels if label not in merged]
        if len(merged) > _LABEL_MAX:
            raise idgrammar.usage("--label", "Too many labels.")
        tx.execute(
            "UPDATE proposals SET labels = ? WHERE id = ?",
            (json.dumps(merged, separators=(",", ":")), unresolved.id),
        )
    if info.refused_reason is not None:
        transition(
            tx,
            unresolved.id,
            "resolve_refused",
            reason=info.refused_reason,
            fields=fields,
            now=when,
        )
        row = get(tx, unresolved.id)
        assert row is not None
        return Proposed("adopted", row)
    if slot is None:
        raise ValueError("a row that runs a model needs a slot policy")
    reserve_slot(tx, slot, now=when)
    lease = leases.acquire_in(tx, unresolved.id)
    transition(tx, unresolved.id, "start_draft", lease=lease, fields=fields, now=when)
    row = get(tx, unresolved.id)
    assert row is not None
    return Proposed("adopted", row, lease)


def candidate_of(p: Proposal) -> dict[str, Any]:
    """The stored candidate snapshot of a row (checked; a damaged one is a corrupt store)."""
    candidate = _json_column(p.data["candidate"], dict)
    try:
        check_candidate(candidate)
    except ValueError:
        raise corrupt() from None
    return candidate


def _unresolved_row(tx: sqlite3.Connection, proposal_id: str) -> Proposal:
    row = get(tx, proposal_id)
    if row is None:
        raise CliError("not_found")
    if row.state != "unresolved":
        raise CliError("refused.not_ready", state=row.state, expected=["unresolved"])
    return row


def resolve_existing(db: Store, proposal_id: str, path: str) -> Proposed | None:
    """The keyed lookup of ``resolve``, run before the target is read.

    If a proposal with the key ``(candidate, path)`` exists it is returned and the unresolved
    row is superseded in the same transaction (a live ``drafting`` match exits 20
    ``already_running``). ``None`` when no proposal has the key: nothing is written and the
    caller goes on to check the target and call ``adopt_resolved``, which repeats the lookup.
    Only an ``unresolved`` row may be resolved (else exit 20 ``not_ready``).
    """
    _text(path, "target")
    with db.write() as tx:
        when = gateway.now()
        row = _unresolved_row(tx, proposal_id)
        decision = decide_resolve(tx, row, path, now=when)
        if decision.kind != "existing":
            return None
        assert decision.proposal is not None
        transition(tx, row.id, "resolve_superseded", reason="superseded", now=when)
        return Proposed("existing", decision.proposal, superseded_unresolved=row.id)


def adopt_resolved(
    db: Store, proposal_id: str, *, info: TargetInfo, slot: SlotPolicy | None = None
) -> Proposed:
    """The ``resolve`` helper: give an ``unresolved`` row its target.

    The same keyed lookup runs first: an existing proposal for the key is returned and the
    unresolved row is superseded (a live ``drafting`` match exits 20 ``already_running``);
    otherwise the row moves to the key and is drafted (or stored ``refused``).
    """
    _check_info(info)
    with db.write() as tx:
        when = gateway.now()
        row = _unresolved_row(tx, proposal_id)
        decision = decide_resolve(tx, row, info.path, now=when)
        if decision.kind == "existing":
            assert decision.proposal is not None and decision.reject_unresolved is not None
            transition(tx, row.id, "resolve_superseded", reason="superseded", now=when)
            return Proposed("existing", decision.proposal, superseded_unresolved=row.id)
        return _adopt(tx, row, info, slot, when)


# --- Retention --------------------------------------------------------------------------------


_TS_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]"
    ".[0-9][0-9][0-9][0-9][0-9][0-9]Z"
)
"""The exact shape of ``store.format_ts`` (``TS_FORMAT``): 27 characters, digits in fixed places."""


def well_formed(column: str) -> str:
    """SQL that is true only for a stored timestamp in the ``format_ts`` shape and a real date
    (``0000-00-00T...`` has the shape but is not one). Text comparison against a cutoff is only
    meaningful for such values: a garbage value must never make a row removable or expirable.
    """
    head = f"substr({column}, 1, 19)"
    return f"({column} GLOB '{_TS_GLOB}' AND datetime({head}) = replace({head}, 'T', ' '))"


def retention_cutoffs(
    *, proposals_seconds: int, backups_seconds: int, open_seconds: int, now: datetime
) -> tuple[str, str, str]:
    """The three retention cutoffs as stored-timestamp text: ``(closed, applied, open)``.

    The one place the windows are validated and turned into cutoffs.
    """
    closed = _seconds(proposals_seconds, "proposals_seconds")
    kept = max(closed, _seconds(backups_seconds, "backups_seconds"))
    opened = _seconds(open_seconds, "open_seconds")
    return (
        format_ts(now - timedelta(seconds=closed)),
        format_ts(now - timedelta(seconds=kept)),
        format_ts(now - timedelta(seconds=opened)),
    )


def removable_where() -> str:
    """The one SQL condition for a row past its retention (parameters: ``removable_params``).

    Used by ``removable_ids`` and by the delete's in-transaction re-check, so the scan and the
    delete cannot drift. A row with a missing or malformed timestamp never matches, nor does a
    row with an ``applies`` row (the live lease is checked by the caller).
    """
    return (
        f"((state IN ({_marks(len(CLOSED_STATES))}) AND {well_formed('finished_at')}"
        " AND finished_at < ?)"
        f" OR (state = 'applied' AND {well_formed('applied_at')} AND applied_at < ?))"
        " AND NOT EXISTS (SELECT 1 FROM applies WHERE proposal_id = proposals.id)"
    )


def removable_params(closed_cutoff: str, applied_cutoff: str) -> tuple[str, ...]:
    """The parameters of ``removable_where``: the closed states, then the two cutoffs."""
    return (*CLOSED_STATES, closed_cutoff, applied_cutoff)


def expirable_where() -> str:
    """The one SQL condition for an open row past ``retention.open`` (parameters: the
    ``OPEN_STATES``, then the open cutoff). A malformed ``updated_at`` never expires a row."""
    return (
        f"state IN ({_marks(len(OPEN_STATES))}) AND {well_formed('updated_at')} AND updated_at < ?"
    )


def expire_open(db: Store, *, open_seconds: int, now: datetime | None = None) -> list[str]:
    """``retention.open``: reject (``expired``) the open rows not updated for ``open_seconds``.

    Rows with a live lease or an ``applies`` row are skipped (a free writer). Returns the ids.
    """
    when = now or gateway.now()
    cutoff = retention_cutoffs(
        proposals_seconds=0, backups_seconds=0, open_seconds=open_seconds, now=when
    )[2]
    done: list[str] = []
    with db.write() as tx:
        found = tx.execute(
            f"SELECT id FROM proposals WHERE {expirable_where()} ORDER BY id",
            (*OPEN_STATES, cutoff),
        ).fetchall()
        for (pid,) in found:
            try:
                transition(tx, pid, "expire", reason="expired", now=when)
            except CliError as exc:
                if exc.details.get("reason") != "already_running":
                    raise
                continue
            done.append(pid)
    return done


def removable_ids(
    db: Store, *, proposals_seconds: int, backups_seconds: int, now: datetime | None = None
) -> list[str]:
    """Rows past their retention (the caller deletes them).

    Closed states: ``retention.proposals`` after ``finished_at``. ``applied``:
    ``max(retention.proposals, retention.backups)`` after ``applied_at``. Open states and
    ``drafting`` never. Rows with a live lease or an ``applies`` row, or with a malformed
    timestamp, are left out.
    """
    when = now or gateway.now()
    closed_cutoff, applied_cutoff, _ = retention_cutoffs(
        proposals_seconds=proposals_seconds,
        backups_seconds=backups_seconds,
        open_seconds=0,
        now=when,
    )
    with db.read() as conn:
        found = conn.execute(
            f"SELECT id FROM proposals WHERE {removable_where()} ORDER BY id",
            removable_params(closed_cutoff, applied_cutoff),
        ).fetchall()
        return [r[0] for r in found if not leases.is_live_in(conn, r[0], when)]


# --- Output objects ---------------------------------------------------------------------------


def _json_column(value: object, kind: type) -> Any:
    try:
        parsed = json.loads(str(value))
    except ValueError:
        raise corrupt() from None
    if not isinstance(parsed, kind):
        raise corrupt()
    return parsed


def to_object(p: Proposal) -> dict[str, Any]:
    """The ``proposal`` output object (``schemas/defs.json#/$defs/proposal``).

    ``changed_lines``, ``changed_ratio`` and ``warnings`` are filled by ``showview.build``.
    """
    d = p.data
    candidate = candidate_of(p)
    target = None
    if d["target_path"] is not None:
        if d["tier"] is None:
            raise corrupt()
        target = {
            "path": d["target_path"],
            "tier": d["tier"],
            "sha256": d["target_sha256"],
            "size": d["target_size"],
        }
    revision_error = d["last_revision_error"]
    return {
        "id": d["id"],
        "state": d["state"],
        "reason": d["reason"],
        "retro_id": d["retro_id"],
        "retro_key": d["retro_key"],
        "candidate_id": d["candidate_id"],
        "candidate": candidate,
        "target": target,
        "refusal": None if d["refusal"] is None else _json_column(d["refusal"], dict),
        "source": d["source"],
        "revision": d["revision"],
        "runs": d["runs"],
        "context_paths": []
        if d["context_paths"] is None
        else _json_column(d["context_paths"], list),
        "last_revision_error": None
        if revision_error is None
        else _json_column(revision_error, dict),
        "outcome": d["outcome"],
        "rationale": d["rationale"],
        "replacements": [] if d["replacements"] is None else _json_column(d["replacements"], list),
        "changed_lines": None,  # filled by showview.build
        "changed_ratio": None,  # filled by showview.build
        "plan_sha256": d["plan_sha256"],
        "post_sha256": d["post_sha256"],
        "labels": _json_column(d["labels"], list),
        "csession_id": d["csession_id"],
        "cost_usd": d["cost_usd"],
        "num_turns": d["num_turns"],
        "warnings": [],  # filled by showview.build
        "created_at": d["created_at"],
        "updated_at": d["updated_at"],
        "drafted_at": d["drafted_at"],
        "applied_at": d["applied_at"],
        "undone_at": d["undone_at"],
        "finished_at": d["finished_at"],
    }


def to_row(p: Proposal) -> dict[str, Any]:
    """The ``row`` object of ``list`` (``schemas/defs.json#/$defs/row``): no model text."""
    d = p.data
    candidate = _json_column(d["candidate"], dict)
    if candidate.get("risk") not in RISKS:
        raise corrupt()
    return {
        "id": d["id"],
        "state": d["state"],
        "reason": d["reason"],
        "retro_id": d["retro_id"],
        "candidate_id": d["candidate_id"],
        "target_path": d["target_path"],
        "tier": d["tier"],
        "risk": candidate["risk"],
        "revision": d["revision"],
        "labels": _json_column(d["labels"], list),
        "updated_at": d["updated_at"],
    }
