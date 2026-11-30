"""``list``: the rows, the filters, the attention rule and the order, from the store only.

Read-only: the caller opens the store read-only; nothing here writes, takes a lease, recovers a
``drafting`` row or looks at a process. Every row is validated on load (``proposals``), and a
stored value outside its closed set or pattern is a corrupt store (exit 12, nothing echoed), so
the printed rows always match ``schemas/defs.json#/$defs/row``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from . import errors, idgrammar, proposals, store

ATTENTION_DAYS = 7

ATTENTION: dict[str, timedelta | None] = {
    "ready": None,
    "failed": timedelta(days=ATTENTION_DAYS),
}
"""The tool-owned attention rule, one entry per state that needs the human: ``None`` means every
proposal in the state, a window means those whose ``updated_at`` is that recent (inclusive).
Every state not listed (``unresolved``, ``stale``, ``drafting``, ``no_change``, ``refused``,
``rejected``, ``applied``, ``undone``) is not an attention item."""

MAX_LIMIT = 1000

_PATH = re.compile(r"/[^\x00]{0,4095}")
_FRACTION = re.compile(r"\.([0-9]{1,9})Z$")


def sortable(ts: str) -> str:
    """A stored timestamp as a fixed-width string whose text order is its time order."""
    match = _FRACTION.search(ts)
    if match is None:
        return ts[:-1] + ".000000000Z"
    return ts[: match.start()] + "." + match.group(1).ljust(9, "0") + "Z"


def _cutoff(now: datetime, window: timedelta) -> str:
    return sortable(store.format_ts(now - window))


def is_attention(state: str, updated_at: str, now: datetime) -> bool:
    """Whether a proposal is an attention item (the rule table above)."""
    if state not in ATTENTION:
        return False
    window = ATTENTION[state]
    return window is None or sortable(updated_at) >= _cutoff(now, window)


_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z")
_ROW_KEYS = frozenset({
    "id", "state", "reason", "retro_id", "candidate_id", "target_path", "tier", "risk",
    "revision", "labels", "updated_at",
})  # fmt: skip
_ALL_REASONS = (
    *errors.STORED_FAILED_REASONS, *proposals.REFUSED_REASONS, *proposals.REJECTED_REASONS,
)  # fmt: skip

_COLUMNS = (
    "id, state, reason, retro_id, candidate_id, target_path, tier, revision, labels, "
    "updated_at, created_at, json_extract(candidate, '$.risk')"
)
"""The only columns ``list`` reads: no replacements, rationale or candidate text."""


def _ts_ok(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 40 and _TS.fullmatch(value) is not None


def _check_row(row: dict[str, Any]) -> dict[str, Any]:
    """The row held to ``schemas/defs.json#/$defs/row``, by hand: every field's closed set or
    pattern. A value outside it is a corrupt store (exit 12), never echoed."""
    if set(row) != _ROW_KEYS:
        raise proposals.corrupt()
    labels = row["labels"]
    path = row["target_path"]
    revision = row["revision"]
    if (
        not isinstance(row["id"], str)
        or idgrammar.PROPOSAL_ID_RE.fullmatch(row["id"]) is None
        or row["state"] not in idgrammar.STATES
        or not (row["reason"] is None or row["reason"] in _ALL_REASONS)
        or not isinstance(row["retro_id"], str)
        or idgrammar.RETRO_ID_RE.fullmatch(row["retro_id"]) is None
        or not isinstance(row["candidate_id"], str)
        or idgrammar.CANDIDATE_RE.fullmatch(row["candidate_id"]) is None
        or (path is not None and (not isinstance(path, str) or _PATH.fullmatch(path) is None))
        or not (row["tier"] is None or row["tier"] in proposals.TIERS)
        or row["risk"] not in proposals.RISKS
        or isinstance(revision, bool)
        or not (isinstance(revision, int) or (isinstance(revision, float) and revision % 1 == 0))
        or not 0 <= revision <= 1000
        or not isinstance(labels, list)
        or len(labels) > 64
        or any(not isinstance(x, str) or idgrammar.LABEL_RE.fullmatch(x) is None for x in labels)
        or len(set(labels)) != len(labels)
        or not _ts_ok(row["updated_at"])
    ):
        raise proposals.corrupt()
    return row


def _row(raw: Sequence[Any]) -> tuple[str, dict[str, Any]]:
    """One selected row as the output row and its sortable ``created_at``."""
    pid, state, reason, retro_id, cid, path, tier, revision, labels, updated, created, risk = raw
    try:
        decoded = json.loads(str(labels))
    except ValueError:
        raise proposals.corrupt() from None
    if not _ts_ok(created):
        raise proposals.corrupt()
    row = _check_row({
        "id": pid, "state": state, "reason": reason, "retro_id": retro_id, "candidate_id": cid,
        "target_path": path, "tier": tier, "risk": risk, "revision": revision, "labels": decoded,
        "updated_at": updated,
    })  # fmt: skip
    return sortable(created), row


def select(
    conn: sqlite3.Connection,
    *,
    states: Sequence[str],
    retro: str | None,
    target: str | None,
    labels: Sequence[str],
    attention: bool,
    limit: int,
    now: datetime,
) -> tuple[list[dict[str, Any]], bool]:
    """The rows for ``list`` and whether more matched than ``limit``.

    Filters combine with AND; ``--state`` values and the attention rule's states combine as sets
    (a state must be in both), and every ``--label`` must be present on the proposal. The order is
    ``created_at`` descending, then id ascending (a total order: ids are unique).
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError("limit out of range")
    wanted = set(states) if states else set(idgrammar.STATES)
    if attention:
        wanted &= set(ATTENTION)
    where = ["state IN (" + ", ".join("?" for _ in wanted) + ")"]
    args: list[Any] = sorted(wanted)
    if retro is not None:
        where.append("retro_id = ?")
        args.append(retro)
    if target is not None:
        where.append("target_path = ?")
        args.append(target)
    unknown = "state NOT IN (" + ", ".join("?" for _ in idgrammar.STATES) + ")"
    try:
        if conn.execute(
            f"SELECT 1 FROM proposals WHERE {unknown} LIMIT 1", idgrammar.STATES
        ).fetchone():
            raise proposals.corrupt()  # a state outside the closed set is never filtered away
    except sqlite3.Error:
        raise proposals.corrupt() from None
    sql = f"SELECT {_COLUMNS} FROM proposals WHERE " + " AND ".join(where)
    try:
        found = conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        raise proposals.corrupt() from None
    rows = []
    for raw in found:
        created, row = _row(raw)
        if attention and not is_attention(row["state"], row["updated_at"], now):
            continue
        if all(x in row["labels"] for x in labels):
            rows.append((created, row))
    rows.sort(key=lambda item: item[1]["id"])
    rows.sort(key=lambda item: item[0], reverse=True)
    shown = [row for _, row in rows[:limit]]
    return shown, len(rows) > limit
