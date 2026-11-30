"""``list``: the rows, the filters, the attention rule and the order, from the store only.

Read-only: the caller opens the store read-only; nothing here writes, takes a lease, recovers a
``drafting`` row or looks at a process. Every row is validated on load (``proposals``), and a
stored value outside its closed set or pattern is a corrupt store (exit 12, nothing echoed), so
the printed rows always match ``schemas/defs.json#/$defs/row``.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from . import idgrammar, proposals, store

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


def _check_row(row: dict[str, Any]) -> dict[str, Any]:
    """The remaining row columns ``to_row`` does not check: ids, path, labels, revision."""
    labels = row["labels"]
    path = row["target_path"]
    revision = row["revision"]
    if (
        idgrammar.RETRO_ID_RE.fullmatch(str(row["retro_id"])) is None
        or idgrammar.CANDIDATE_RE.fullmatch(str(row["candidate_id"])) is None
        or (path is not None and (not isinstance(path, str) or _PATH.fullmatch(path) is None))
        or isinstance(revision, bool)
        or not isinstance(revision, int)
        or not 0 <= revision <= 1000
        or len(labels) > 64
        or len(set(map(str, labels))) != len(labels)
        or any(
            not isinstance(x, str)
            or len(x) > 321
            or idgrammar.LABEL_RE.fullmatch(x) is None
            for x in labels
        )
    ):
        raise proposals.corrupt()
    return row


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
        if conn.execute(f"SELECT 1 FROM proposals WHERE {unknown} LIMIT 1", idgrammar.STATES).fetchone():
            raise proposals.corrupt()  # a state outside the closed set is never filtered away
    except sqlite3.Error:
        raise proposals.corrupt() from None
    sql = f"{proposals._SELECT} WHERE " + " AND ".join(where)  # pyright: ignore[reportPrivateUsage]
    try:
        found = proposals._load(conn.execute(sql, args).fetchall())  # pyright: ignore[reportPrivateUsage]
    except sqlite3.Error:
        raise proposals.corrupt() from None
    rows = []
    for p in found:
        if attention and not is_attention(p.state, str(p.data["updated_at"]), now):
            continue
        row = _check_row(proposals.to_row(p))
        if all(x in row["labels"] for x in labels):
            rows.append((sortable(str(p.data["created_at"])), row))
    rows.sort(key=lambda item: item[1]["id"])
    rows.sort(key=lambda item: item[0], reverse=True)
    shown = [row for _, row in rows[:limit]]
    return shown, len(rows) > limit
