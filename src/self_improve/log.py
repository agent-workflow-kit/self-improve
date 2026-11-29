"""``log.jsonl``: the hash-only operational log of the tool's own state changes.

Four record kinds, one function each: ``proposal_state``, ``scan``, ``prune`` and ``recovered``.
Every function takes keyword-only, typed fields and checks each against a closed enum, an id or
hash pattern or a non-negative number before anything is written, so no model, retro or file
text can enter a record: a free-text value is a ``ValueError`` (a programmer error), never a
line in the file. ``tests/test_log.py`` pins the field sets to ``schemas/log.json``.

The log is operational, not a safety record, and it is written after the state change it
describes, so a failure to append never fails the command: each function returns ``False`` and
the caller may warn. A bad argument still raises ``ValueError``.

``_write`` also returns ``False`` for ``refused.state_unsafe``, so callers must have passed the
state-directory check (``statedir.ensure_state_dir``) before they call any function here; an
unsafe directory is otherwise silent.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from . import appendlog, gateway
from .audit import (
    ACTIONS,
    ACTOR_RE,
    ATTEMPT_ID_RE,
    CANDIDATE_ID_RE,
    DECISION_ID_RE,
    MAX_DECISION_IDS,
    MAX_REVISION,
    PROPOSAL_ID_RE,
    RETRO_ID_RE,
    SHA256_RE,
)
from .errors import CliError
from .store import format_ts

NAME = "log.jsonl"

STATES = (
    "drafting",
    "ready",
    "no_change",
    "unresolved",
    "refused",
    "failed",
    "stale",
    "applied",
    "rejected",
    "undone",
)
REASONS = (
    "session_not_started",
    "claude_session_error",
    "no_artifact",
    "artifact_invalid",
    "identity_mismatch",
    "marker_mismatch",
    "invalid_edit",
    "session_blocked",
    "session_needs_input",
    "session_unreported",
    "session_killed",
    "session_timeout",
    "session_lost",
    "session_failed",
    "runner_lost",
    "hook_escalated",
    "hook_vetoed",
    "interrupted",
    "write_failed",
    "refused_target",
    "plugin_cache",
    "user",
    "superseded",
    "expired",
)
RECOVERED_RESULTS = ("applied", "undone", "failed", "stale")
CSESSION_ID_RE = re.compile(r"^cs-[a-z2-7]{8}(?![\s\S])")
SCAN_COUNTS = (
    "retros",
    "drafted",
    "unresolved",
    "failed",
    "skipped",
    "filtered",
    "capped",
    "deferred",
)
PRUNE_COUNTS = ("proposals", "backups", "session_artifacts", "sessions", "temp_files")


def _match(regex: re.Pattern[str], value: object, field: str) -> str:
    if not isinstance(value, str) or regex.match(value) is None:
        raise ValueError(f"log field {field} is not a valid value")
    return value


def _choice(options: Sequence[str], value: object, field: str) -> str:
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"log field {field} is not one of the allowed values")
    return value


def _count(value: object, field: str, maximum: int | None = None) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or (maximum is not None and value > maximum)
    ):
        raise ValueError(f"log field {field} must be a non-negative integer")
    return value


def _head(action: str, actor: str | None) -> dict[str, Any]:
    record: dict[str, Any] = {"ts": format_ts(gateway.now())}
    if actor is not None:
        record["actor"] = _match(ACTOR_RE, actor, "actor")
    record["action"] = action
    return record


def _write(record: dict[str, Any]) -> bool:
    try:
        return appendlog.append(NAME, record)
    except CliError:
        return False


def proposal_state(
    *,
    proposal_id: str,
    state: str,
    reason: str | None,
    retro_id: str,
    candidate_id: str,
    revision: int,
    target_sha256: str | None,
    csession_id: str | None,
    cost_usd: float | None,
    num_turns: int | None,
    decision_ids: Sequence[str] = (),
    actor: str | None = None,
) -> bool:
    """A proposal entered ``state``. ``False`` when the append failed."""
    record = _head("proposal_state", actor)
    record["proposal_id"] = _match(PROPOSAL_ID_RE, proposal_id, "proposal_id")
    record["state"] = _choice(STATES, state, "state")
    record["reason"] = None if reason is None else _choice(REASONS, reason, "reason")
    record["retro_id"] = _match(RETRO_ID_RE, retro_id, "retro_id")
    record["candidate_id"] = _match(CANDIDATE_ID_RE, candidate_id, "candidate_id")
    record["revision"] = _count(revision, "revision", MAX_REVISION)
    record["target_sha256"] = (
        None if target_sha256 is None else _match(SHA256_RE, target_sha256, "target_sha256")
    )
    record["csession_id"] = (
        None if csession_id is None else _match(CSESSION_ID_RE, csession_id, "csession_id")
    )
    if cost_usd is not None:
        message = "log field cost_usd must be a finite non-negative number"
        if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
            raise ValueError(message)
        try:
            cost_usd = float(cost_usd)  # an int beyond the float range raises OverflowError
        except OverflowError:
            raise ValueError(message) from None
        if not math.isfinite(cost_usd) or cost_usd < 0:
            raise ValueError(message)
    record["cost_usd"] = cost_usd
    record["num_turns"] = None if num_turns is None else _count(num_turns, "num_turns")
    if isinstance(decision_ids, str) or len(decision_ids) > MAX_DECISION_IDS:
        raise ValueError("log field decision_ids is not valid")
    record["decision_ids"] = [_match(DECISION_ID_RE, d, "decision_ids") for d in decision_ids]
    return _write(record)


def scan(
    *,
    retros: int,
    drafted: int,
    unresolved: int,
    failed: int,
    skipped: int,
    filtered: int,
    capped: int,
    deferred: int,
    actor: str | None = None,
) -> bool:
    """A scan summary (the counts of the command's output)."""
    values = {
        "retros": retros,
        "drafted": drafted,
        "unresolved": unresolved,
        "failed": failed,
        "skipped": skipped,
        "filtered": filtered,
        "capped": capped,
        "deferred": deferred,
    }
    record = _head("scan", actor)
    for name in SCAN_COUNTS:
        record[name] = _count(values[name], name)
    return _write(record)


def prune(
    *,
    proposals: int,
    backups: int,
    session_artifacts: int,
    sessions: int,
    temp_files: int,
    actor: str | None = None,
) -> bool:
    """A prune summary (the counts of the command's output)."""
    values = {
        "proposals": proposals,
        "backups": backups,
        "session_artifacts": session_artifacts,
        "sessions": sessions,
        "temp_files": temp_files,
    }
    record = _head("prune", actor)
    record["removed"] = {name: _count(values[name], name) for name in PRUNE_COUNTS}
    return _write(record)


def recovered(
    *,
    attempt_id: str,
    proposal_id: str,
    apply_action: str,
    result: str,
    actor: str | None = None,
) -> bool:
    """Recovery settled a crashed apply."""
    record = _head("recovered", actor)
    record["attempt_id"] = _match(ATTEMPT_ID_RE, attempt_id, "attempt_id")
    record["proposal_id"] = _match(PROPOSAL_ID_RE, proposal_id, "proposal_id")
    record["apply_action"] = _choice(ACTIONS, apply_action, "apply_action")
    record["result"] = _choice(RECOVERED_RESULTS, result, "result")
    return _write(record)
