"""``audit.jsonl``: the attempted/outcome record pair for every write to a user file.

This is the only way to write the audit log; ``accept`` and ``undo`` (and recovery) go through
three calls and have no other way to name a field:

    pending = audit.prepare(context)        # draws the attempt id, reads the file size (no write)
    ... insert the ``applies`` row with pending.attempt_id and pending.offset ...
    pending.attempted()                     # durable before it returns; raises on failure
    ... write the user file ...
    pending.finish("applied")               # the outcome; at most once per attempt id

If ``attempted()`` raises (exit 12 ``store_unwritable``) nothing was appended and the caller must
not touch the user file. ``finish`` is skipped (returns ``False``) when an outcome record for the
attempt is already in the file after the recorded offset. ``recover`` is the same append for a
crashed run: it copies the actor fields and inputs of the ``attempted`` record found at or after
the offset and adds ``recovered: true``.

The log is hash-only. Every field is checked against the pattern in ``schemas/defs.json`` (a
test pins the copies below to it), so a record cannot carry text: ids, hashes, enums, booleans
and the target path are the only values it accepts. The target path is the one documented
exception (it is what is audited); it is written ``\\u``-escaped like everything else.
"""

from __future__ import annotations

import base64
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from . import appendlog, gateway
from .store import format_ts

NAME = "audit.jsonl"

TIMESTAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z(?![\s\S])"
)
ACTOR_RE = re.compile(r"^(human|auto):[A-Za-z0-9._@/-]{1,64}(?![\s\S])")
DECISION_ID_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}(?![\s\S])")
ATTEMPT_ID_RE = re.compile(r"^at-[a-z2-7]{26}(?![\s\S])")
PATH_RE = re.compile(r"^/[^\x00]{0,4095}(?![\s\S])")
SHA256_RE = re.compile(r"^[0-9a-f]{64}(?![\s\S])")
PROPOSAL_ID_RE = re.compile(r"^sp-[a-z2-7]{8}(?![\s\S])")
RETRO_ID_RE = re.compile(r"^ra-[a-z2-7]{8}(?![\s\S])")
CANDIDATE_ID_RE = re.compile(r"^c([1-9]|1[0-9]|20)(?![\s\S])")

ACTIONS = ("accept", "undo")
ACTOR_SOURCES = ("flag", "tty", "default")
TIERS = ("ordinary", "sensitive")
OUTCOMES = {
    "accept": ("applied", "failed", "stale"),
    "undo": ("undone", "failed", "stale"),
}
MAX_DECISION_IDS = 16
MAX_REVISION = 1000

Action = Literal["accept", "undo"]
INPUT_FIELDS = (
    "proposal_id",
    "retro_id",
    "candidate_id",
    "revision",
    "plan_sha256",
    "tier",
    "pre_sha256",
    "post_sha256",
)


@dataclass(frozen=True)
class AuditInputs:
    """The eight ``inputs`` fields, all required on every record."""

    proposal_id: str
    retro_id: str
    candidate_id: str
    revision: int
    plan_sha256: str
    tier: str
    pre_sha256: str
    post_sha256: str
    """On ``attempted`` this is the planned post-image."""


@dataclass(frozen=True)
class AuditContext:
    """Everything one attempt records besides the result."""

    actor: str
    actor_source: str
    stdin_tty: bool
    action: str
    target: str
    inputs: AuditInputs
    decision_ids: Sequence[str] = ()


def new_attempt_id() -> str:
    """``at-`` plus 26 lowercase base32 characters (128 random bits)."""
    raw = base64.b32encode(secrets.token_bytes(16)).decode("ascii").lower().rstrip("=")
    return f"at-{raw}"


def _match(regex: re.Pattern[str], value: object, field: str) -> None:
    if not isinstance(value, str) or regex.match(value) is None:
        raise ValueError(f"audit field {field} is not a valid value")


def _check_context(ctx: AuditContext) -> None:
    _match(ACTOR_RE, ctx.actor, "actor")
    if ctx.actor_source not in ACTOR_SOURCES:
        raise ValueError("audit field actor_source is not valid")
    if not isinstance(ctx.stdin_tty, bool):
        raise ValueError("audit field stdin_tty must be a bool")
    if ctx.action not in ACTIONS:
        raise ValueError("audit field action is not valid")
    _match(PATH_RE, ctx.target, "target")
    if isinstance(ctx.decision_ids, str) or len(ctx.decision_ids) > MAX_DECISION_IDS:
        raise ValueError("audit field decision_id is not valid")
    for decision in ctx.decision_ids:
        _match(DECISION_ID_RE, decision, "decision_id")
    inputs = ctx.inputs
    _match(PROPOSAL_ID_RE, inputs.proposal_id, "proposal_id")
    _match(RETRO_ID_RE, inputs.retro_id, "retro_id")
    _match(CANDIDATE_ID_RE, inputs.candidate_id, "candidate_id")
    if (
        isinstance(inputs.revision, bool)
        or not isinstance(inputs.revision, int)
        or not 1 <= inputs.revision <= MAX_REVISION
    ):
        raise ValueError("audit field revision is not valid")
    _match(SHA256_RE, inputs.plan_sha256, "plan_sha256")
    if inputs.tier not in TIERS:
        raise ValueError("audit field tier is not valid")
    _match(SHA256_RE, inputs.pre_sha256, "pre_sha256")
    _match(SHA256_RE, inputs.post_sha256, "post_sha256")


def _record(
    ctx: AuditContext, attempt_id: str, result: str, *, recovered: bool = False
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "ts": format_ts(gateway.now()),
        "actor": ctx.actor,
        "actor_source": ctx.actor_source,
        "stdin_tty": ctx.stdin_tty,
    }
    if len(ctx.decision_ids) == 1:
        record["decision_id"] = ctx.decision_ids[0]
    elif ctx.decision_ids:
        record["decision_id"] = list(ctx.decision_ids)
    record["attempt_id"] = attempt_id
    record["action"] = ctx.action
    record["target"] = ctx.target
    record["inputs"] = {name: getattr(ctx.inputs, name) for name in INPUT_FIELDS}
    record["result"] = result
    if recovered:
        record["recovered"] = True
    return record


def _has_outcome(attempt_id: str) -> appendlog.Predicate:
    def check(records: list[dict[str, Any]]) -> bool:
        return any(
            r.get("attempt_id") == attempt_id and r.get("result") != "attempted" for r in records
        )

    return check


def size() -> int:
    """The audit file's size now: the ``audit_offset`` for the ``applies`` row (0 if absent)."""
    return appendlog.size(NAME)


def read(offset: int = 0) -> list[dict[str, Any]]:
    """The audit records from byte ``offset`` (torn or malformed lines are skipped)."""
    return appendlog.read_from(NAME, offset)


class Pending:
    """One attempt that has an id and an offset; ``attempted`` then ``finish``, in that order."""

    def __init__(self, ctx: AuditContext, attempt_id: str, offset: int) -> None:
        # A frozen copy: the caller's ``decision_ids`` list may change after ``prepare`` checked it.
        self._ctx = replace(ctx, decision_ids=tuple(ctx.decision_ids))
        self.attempt_id = attempt_id
        self.offset = offset
        self._attempted = False
        self._finished = False

    def attempted(self) -> None:
        """Append the ``attempted`` record durably. Raises ``CliError`` (12 ``store_unwritable``)
        with nothing appended; the caller then writes nothing to a user file."""
        if self._attempted:
            raise RuntimeError("the attempted record was already written")
        appendlog.append(NAME, _record(self._ctx, self.attempt_id, "attempted"))
        self._attempted = True

    def finish(self, result: str) -> bool:
        """Append the outcome unless one is already there after ``offset``; ``True`` if written.

        ``result`` must belong to the action (``applied`` only for accept, ``undone`` only for
        undo, ``failed`` and ``stale`` for both). Raises ``CliError`` when the append fails; the
        caller keeps its ``applies`` row so recovery can write the outcome later.
        """
        if not self._attempted:
            raise RuntimeError("finish() before attempted()")
        if result not in OUTCOMES[self._ctx.action]:
            raise ValueError("audit result does not belong to this action")
        if self._finished:
            return False
        written = appendlog.append(
            NAME,
            _record(self._ctx, self.attempt_id, result),
            unless=_has_outcome(self.attempt_id),
            offset=self.offset,
        )
        self._finished = True
        return written


def prepare(ctx: AuditContext) -> Pending:
    """Validate the context, draw the attempt id and read the offset; writes nothing."""
    if not isinstance(ctx.decision_ids, str):
        ctx = replace(ctx, decision_ids=tuple(ctx.decision_ids))  # validate the copy we keep
    _check_context(ctx)
    return Pending(ctx, new_attempt_id(), size())


def _context_from_attempted(record: Mapping[str, Any]) -> AuditContext | None:
    """Rebuild a context from a parsed ``attempted`` record, or ``None`` if it is not valid."""
    try:
        raw = record["inputs"]
        if set(raw) != set(INPUT_FIELDS):
            return None
        decision = record.get("decision_id")
        if decision is None:
            ids: tuple[str, ...] = ()
        elif isinstance(decision, str):
            ids = (decision,)
        elif isinstance(decision, list):
            ids = tuple(decision)
        else:
            return None
        ctx = AuditContext(
            actor=record["actor"],
            actor_source=record["actor_source"],
            stdin_tty=record["stdin_tty"],
            action=record["action"],
            target=record["target"],
            inputs=AuditInputs(**{name: raw[name] for name in INPUT_FIELDS}),
            decision_ids=ids,
        )
        _check_context(ctx)
    except (KeyError, TypeError, ValueError):
        return None
    return ctx


_RECORD_KEYS = frozenset(
    {"ts", "actor", "actor_source", "stdin_tty", "decision_id", "attempt_id", "action"}
    | {"target", "inputs", "result", "recovered"}
)
_REQUIRED_KEYS = _RECORD_KEYS - {"decision_id", "recovered"}


def record_valid(record: Mapping[str, Any]) -> bool:
    """Whether ``record`` is a well-formed audit record (any phase): exactly the documented keys,
    every value matching the pattern of ``schemas/defs.json``. ``export`` prints only these."""
    keys = set(record)
    if not _REQUIRED_KEYS <= keys <= _RECORD_KEYS:
        return False
    if not isinstance(record["ts"], str) or TIMESTAMP_RE.match(record["ts"]) is None:
        return False
    if "recovered" in record and not isinstance(record["recovered"], bool):
        return False
    attempt_id = record["attempt_id"]
    if not isinstance(attempt_id, str) or ATTEMPT_ID_RE.match(attempt_id) is None:
        return False
    ctx = _context_from_attempted(record)
    if ctx is None:
        return False
    result = record["result"]
    return result == "attempted" or (isinstance(result, str) and result in OUTCOMES[ctx.action])


def recover(attempt_id: str, offset: int, result: str) -> bool:
    """Write the recovered outcome for a crashed attempt; ``True`` if a record was appended.

    Reads from ``offset``: needs the ``attempted`` record of ``attempt_id`` (``False`` when it is
    missing or not a valid record) and no outcome record after it (``False`` when one exists).
    ``False`` therefore covers three cases (no attempted record, an outcome already there, an
    invalid attempted record); a caller must not take ``False`` as proof that an outcome exists.
    The new record copies the attempted record's actor fields and inputs and adds
    ``recovered: true``. Raises ``CliError`` when the append fails, and ``ValueError`` when
    ``result`` does not belong to the attempted record's action.
    """
    _match(ATTEMPT_ID_RE, attempt_id, "attempt_id")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    ctx_holder: list[AuditContext] = []

    def skip(records: list[dict[str, Any]]) -> bool:
        attempted = [
            r
            for r in records
            if r.get("attempt_id") == attempt_id and r.get("result") == "attempted"
        ]
        if _has_outcome(attempt_id)(records) or not attempted:
            return True
        ctx = _context_from_attempted(attempted[0])
        if ctx is None:
            return True
        if result not in OUTCOMES[ctx.action]:
            raise ValueError("audit result does not belong to this action")
        ctx_holder[:] = [ctx]
        return False

    # The record needs the context found under the lock, so it is built after ``skip`` passed.
    return appendlog.append(
        NAME,
        lambda: _record(ctx_holder[0], attempt_id, result, recovered=True),
        unless=skip,
        offset=offset,
    )
