"""Read a stored retro through ``session-audit`` and build the candidate snapshot.

The only reader of retros in this tool (``propose`` and ``scan`` call it; every later command
works from the snapshot stored on the proposal row and never reaches session-audit). Two calls
decide the outcome, each with a 60 s timeout (docs/interface.md, Order of checks, step 4):

1. ``retro show RETRO_ID --json``: the retro, its ``key``, findings and candidates;
2. ``retro list --key <key> --state done --limit 1000 --json``: supersession is read from the
   row whose ``id`` equals the retro id, never from ``retro show``.

Validation is lazy. ``read_retro`` keeps only what the outcome needs: the retro id, its state
and key (strict), and the findings and candidates as lists of objects with a string ``id``.
The selected candidate and the findings it cites are validated in full (``Retro.snapshot``)
against the constraints of the pinned copies in ``schemas/pinned/`` (``tests/test_retro.py``
cross-checks this validator against those schemas), with the tolerant limits of ``_finding``
and ``_candidate``; an unused finding or candidate, and every other field, is ignored.
Everything session-audit prints is untrusted text: failures report fixed messages and
closed details, never its output.

All subprocess work goes through ``gateway.run`` (called as an attribute so tests can patch it).
The environment is inherited: session-audit finds its own store and config through it, and no
untrusted text is ever placed in argv or env.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from . import gateway, idgrammar, parse
from .errors import CliError

PROGRAM = "session-audit"
MIN_VERSION: tuple[int, int, int] = (0, 30, 0)
"""The first release that ships ``retro show --json`` and ``retro list`` with ``superseded``.

session-audit 0.4.0 to 0.29.0 print stubs for ``retro`` and exit 1; 0.30.0 (2026-11-26) is the
first real one.
"""
CALL_TIMEOUT = 60.0
VERSION_TIMEOUT = 15.0
SHOW_MAX_BYTES = 2 * 1024 * 1024
LIST_MAX_BYTES = 4 * 1024 * 1024
LIST_DONE_MAX_BYTES = 64 * 1024 * 1024
"""``list_done`` only: each row of the unkeyed ``--state done --limit 1000`` list carries its
``scope.sessions`` (up to 500 full ids), so the cap of the keyed list would be exceeded by a
few hundred large retros."""
LIST_DONE_MAX_NODES = 2_000_000
"""``list_done`` only: the node cap of its parse (every other parse keeps ``parse.MAX_NODES``,
100 000). One row has about 1100 nodes (500 session ids plus its fields), so 1000 rows need about
1.1 million; 2 million leaves headroom. Depth limits are unchanged."""
VERSION_MAX_BYTES = 4096
LIST_LIMIT = 1000

TITLE_MAX = 120
DETAIL_MAX = 1500
FINDINGS_MAX = 50
CANDIDATES_MAX = 20
SESSIONS_MAX = 500

_VERSION_RE = re.compile(
    r"session-audit (\d+)\.(\d+)\.(\d+)"
    r"(?:(?:a|b|rc)\d{1,9})?(?:\.post\d{1,9})?(?:\.dev\d{1,9})?"
    r"(?:\+[0-9A-Za-z]{1,32}(?:[._-][0-9A-Za-z]{1,32}){0,8})?\Z",
    re.ASCII,
)
_STATES = frozenset(
    {"digesting", "running", "validating", "done", "failed", "escalated", "canceled"}
)
_TARGET_CLASSES = frozenset(
    {"skill", "instructions_file", "config", "permission_profile", "workflow"}
)
_RISKS = frozenset({"high", "medium"})
_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_FINDING_ID = re.compile(r"f([1-9]|[1-4][0-9]|50)", re.ASCII)
_CANDIDATE_ID = re.compile(r"c([1-9]|1[0-9]|20)", re.ASCII)
_SESSION_REF = re.compile(r"s([1-9][0-9]{0,1}|[1-4][0-9]{2}|500)", re.ASCII)


class _Mismatch(Exception):
    """A document does not match the pinned schema (carries no text from the document)."""


# --- failures ---------------------------------------------------------------------------------


def _failed(reason: str) -> CliError:
    return CliError(f"failed.{reason}")


def _not_done(retro_id: str) -> CliError:
    return CliError("refused.retro_not_done", retro_id=retro_id)


# --- calling session-audit --------------------------------------------------------------------


def _start_failure(result: gateway.CallResult) -> CliError:
    missing = result.error is not None and result.error.startswith(
        ("FileNotFoundError", "NotADirectoryError")
    )
    return _failed("session_audit_missing" if missing else "session_audit_error")


def _call(argv: list[str], *, timeout: float, max_bytes: int) -> gateway.CallResult:
    result = gateway.run(
        [PROGRAM, *argv], timeout=timeout, max_output=max_bytes, grace=gateway.DEFAULT_GRACE
    )
    if result.returncode is None:
        raise _start_failure(result)
    return result


def _version_of(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.fullmatch(text.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def check_version() -> tuple[int, int, int]:
    """Step 3: session-audit is installed and at least ``MIN_VERSION``; return its version.

    Missing is ``session_audit_missing``; older is ``session_audit_too_old``; a program that
    fails or prints something else for ``--version`` is ``session_audit_error``.
    """
    result = _call(["--version"], timeout=VERSION_TIMEOUT, max_bytes=VERSION_MAX_BYTES)
    if not result.ok:
        raise _failed("session_audit_error")
    version = _version_of(result.stdout)
    if version is None:
        raise _failed("session_audit_error")
    if version < MIN_VERSION:
        raise _failed("session_audit_too_old")
    return version


def _document(
    result: gateway.CallResult, *, max_bytes: int, max_nodes: int = parse.MAX_NODES
) -> dict[str, Any]:
    """The JSON object a successful call printed, or ``session_audit_error``."""
    if not result.ok or not result.stdout.strip():
        raise _failed("session_audit_error")
    try:
        document = parse.parse_text("json", result.stdout, max_bytes=max_bytes, max_nodes=max_nodes)
    except parse.ParseError:
        raise _failed("session_audit_error") from None
    if not isinstance(document, dict):
        raise _failed("session_audit_error")
    return document


def _check_exit(result: gateway.CallResult, *, retro_id: str, unknown_is_not_found: bool) -> None:
    """Map a nonzero exit of ``retro show`` or ``retro list`` before the output is read.

    Exit 10 of ``retro show`` is an unknown (or deleted, or unreadable) retro. Every other exit,
    exit 2 included, is ``session_audit_error``: session-audit's exit 2 is a usage error or an
    invalid configuration, not a missing command (releases without the command are stubs that
    exit 1, or are refused earlier by the version gate). Only ``check_version`` reports
    ``session_audit_too_old`` and ``session_audit_missing``.
    """
    if result.timed_out or result.truncated or result.returncode == 0:
        return
    if result.returncode == 10 and unknown_is_not_found:
        raise CliError("not_found", retro_id=retro_id)
    raise _failed("session_audit_error")


# --- validation of the used fields ------------------------------------------------------------


def _need(condition: bool) -> None:
    if not condition:
        raise _Mismatch


def _string(value: object) -> str:
    """A string that can be stored as UTF-8 (a lone surrogate from a ``\\ud800`` escape cannot)."""
    _need(isinstance(value, str))
    assert isinstance(value, str)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _Mismatch from None
    return value


def _text(value: object, maximum: int) -> str:
    text = _string(value)
    _need(1 <= len(text) <= maximum)
    return text


def _matching(value: object, pattern: re.Pattern[str]) -> str:
    text = _string(value)
    _need(pattern.fullmatch(text) is not None)
    return text


def _array(value: object, low: int, high: int | None) -> list[Any]:
    _need(isinstance(value, list) and low <= len(value) and (high is None or len(value) <= high))
    assert isinstance(value, list)
    return value


def _unique_ids(items: list[Any], pattern: re.Pattern[str]) -> list[str]:
    ids = [_matching(item, pattern) for item in items]
    _need(len(set(ids)) == len(ids))
    return ids


def _field(obj: dict[str, Any], name: str) -> Any:
    _need(name in obj)
    return obj[name]


def _objects(value: object) -> list[dict[str, Any]]:
    """The structural minimum of ``findings`` and ``candidates``: objects with a string ``id``."""
    items = _array(value, 0, None)
    for item in items:
        _need(isinstance(item, dict) and isinstance(item.get("id"), str))
    return items


def _optional_text(value: object) -> str | None:
    """A string of any length; the empty string is stored as ``None`` (shown as "missing")."""
    return _string(value) or None


def _finding(item: dict[str, Any]) -> dict[str, str | None]:
    """A cited finding; ``build_snapshot`` cuts title and detail, so only their type counts."""
    return {
        "id": _matching(_field(item, "id"), _FINDING_ID),
        "title": _optional_text(_field(item, "title")),
        "detail": _optional_text(_field(item, "detail")),
    }


def _candidate(item: dict[str, Any]) -> dict[str, Any]:
    """The selected candidate. Cited ids beyond the first 50 are cut and repeats collapsed."""
    target_class = _field(item, "target_class")
    _need(isinstance(target_class, str) and target_class in _TARGET_CLASSES)
    risk = _field(item, "risk")
    _need(isinstance(risk, str) and risk in _RISKS)
    cited = _array(_field(item, "findings"), 1, None)[:FINDINGS_MAX]
    return {
        "id": _matching(_field(item, "id"), _CANDIDATE_ID),
        "target_class": target_class,
        "target_hint": _text(_field(item, "target_hint"), 200),
        "proposal": _text(_field(item, "proposal"), DETAIL_MAX),
        "findings": list(dict.fromkeys(_matching(i, _FINDING_ID) for i in cited)),
        "risk": risk,
        "sessions": _unique_ids(_array(_field(item, "sessions"), 0, SESSIONS_MAX), _SESSION_REF),
    }


def _only(items: list[dict[str, Any]], item_id: str) -> dict[str, Any] | None:
    """The one item with this id (``None`` when none; a repeated id is a mismatch)."""
    found = [item for item in items if item["id"] == item_id]
    _need(len(found) <= 1)
    return found[0] if found else None


@dataclass(frozen=True)
class Retro:
    """The used fields of one ``retro show`` document; candidates and findings stay raw."""

    id: str
    state: str
    key: str
    findings: list[dict[str, Any]]
    candidates: list[dict[str, Any]]

    def snapshot(self, candidate_id: str) -> dict[str, Any] | None:
        """The candidate snapshot (``candidate_snapshot`` in schemas/defs.json), or ``None``.

        Only the selected candidate and the findings it cites are validated.
        """
        try:
            raw = _only(self.candidates, candidate_id)
            if raw is None:
                return None
            candidate = _candidate(raw)
            cited: dict[str, dict[str, str | None]] = {}
            for finding_id in candidate["findings"]:
                found = _only(self.findings, finding_id)
                if found is not None:
                    cited[finding_id] = _finding(found)
        except _Mismatch:
            raise _failed("session_audit_error") from None
        return build_snapshot(candidate, cited)


def _parse_show(document: dict[str, Any]) -> Retro:
    state = _field(document, "state")
    _need(isinstance(state, str) and state in _STATES)
    return Retro(
        id=_matching(_field(document, "id"), idgrammar.RETRO_ID_RE),
        state=state,
        key=_matching(_field(document, "key"), _SHA256),
        findings=_objects(_field(document, "findings")),
        candidates=_objects(_field(document, "candidates")),
    )


def _row_of(document: dict[str, Any], retro_id: str) -> dict[str, Any] | None:
    """The one validated ``retro list`` row for ``retro_id`` (``None`` when there is none).

    Other rows are ignored, valid or not: only the row that decides the outcome is checked.
    """
    rows = _array(_field(document, "retros"), 0, LIST_LIMIT)
    _need(isinstance(_field(document, "truncated"), bool))
    found: dict[str, Any] | None = None
    for row in rows:
        _need(isinstance(row, dict))
        if row.get("id") != retro_id:
            continue
        _need(found is None)
        state = _field(row, "state")
        _need(isinstance(state, str) and state in _STATES)
        _matching(_field(row, "key"), _SHA256)
        _need(isinstance(_field(row, "superseded"), bool))
        found = row
    return found


ProbeOutcome = Literal[
    "rows",
    "no_rows",
    "retro_list_mismatch",
    "session_audit_error",
    "session_audit_missing",
]
"""What ``probe_list`` found; ``rows`` is a pass and the others are the check's reasons."""


def probe_list() -> ProbeOutcome:
    """``session-audit retro list --json --limit 1`` and the fields this tool reads of a row.

    Used by ``validate --probe``. A row needs a 64-hex ``key`` and a boolean ``superseded``;
    nothing the sibling prints is returned.
    """
    argv = ["retro", "list", "--json", "--limit", "1"]
    try:
        result = _call(argv, timeout=CALL_TIMEOUT, max_bytes=LIST_MAX_BYTES)
    except CliError as exc:
        if exc.details.get("reason") == "session_audit_missing":
            return "session_audit_missing"
        return "session_audit_error"
    if result.timed_out or result.truncated or result.returncode != 0:
        return "session_audit_error"
    try:
        document = _document(result, max_bytes=LIST_MAX_BYTES)
        rows = _array(_field(document, "retros"), 0, 1)
        _need(isinstance(_field(document, "truncated"), bool))
        for row in rows:
            _need(isinstance(row, dict))
            _matching(_field(row, "key"), _SHA256)
            _need(isinstance(_field(row, "superseded"), bool))
    except _Mismatch:
        return "retro_list_mismatch"
    except CliError:
        return "session_audit_error"  # not a JSON object: as every other reader call
    return "rows" if rows else "no_rows"


# --- the snapshot -----------------------------------------------------------------------------


def build_snapshot(
    candidate: dict[str, Any], findings: dict[str, dict[str, str | None]]
) -> dict[str, Any]:
    """The stored candidate: its fields plus the cited findings copied as ``{id, title, detail}``.

    ``title`` is cut to 120 and ``detail`` to 1500 characters (code points), at most 50 findings
    are kept, and a cited finding that the retro does not have (or whose text is empty) is stored
    with null title and detail (shown as "missing"). ``risk`` and ``sessions`` are the
    tool-written values; they are copied as read.
    """
    cited: list[dict[str, str | None]] = []
    for finding_id in candidate["findings"][:FINDINGS_MAX]:
        found = findings.get(finding_id)
        title = None if found is None else found["title"]
        detail = None if found is None else found["detail"]
        cited.append(
            {
                "id": finding_id,
                "title": None if title is None else title[:TITLE_MAX],
                "detail": None if detail is None else detail[:DETAIL_MAX],
            }
        )
    return {
        "target_class": candidate["target_class"],
        "target_hint": candidate["target_hint"],
        "proposal": candidate["proposal"],
        "findings": cited,
        "risk": candidate["risk"],
        "sessions": list(candidate["sessions"]),
    }


# --- the two calls ----------------------------------------------------------------------------


def read_retro(retro_id: str, *, allow_superseded: bool = False) -> Retro:
    """Step 4 up to the candidate check: ``retro show`` then ``retro list --key``.

    Raises exit 10 ``not_found`` for an unknown or deleted retro, exit 20 ``retro_not_done`` for a
    retro that is not ``done``, has no ``done`` list row, or is superseded without
    ``allow_superseded``, and exit 12 ``session_audit_*`` for every failure of the program or
    mismatch with the pinned schemas. The version is checked separately (``check_version``).
    """
    if idgrammar.RETRO_ID_RE.fullmatch(retro_id) is None:
        raise ValueError("retro_id must be a full session-audit retro id")
    shown = _call(
        ["retro", "show", retro_id, "--json"], timeout=CALL_TIMEOUT, max_bytes=SHOW_MAX_BYTES
    )
    _check_exit(shown, retro_id=retro_id, unknown_is_not_found=True)
    try:
        retro = _parse_show(_document(shown, max_bytes=SHOW_MAX_BYTES))
        _need(retro.id == retro_id)
    except _Mismatch:
        raise _failed("session_audit_error") from None
    if retro.state != "done":
        raise _not_done(retro_id)
    listed = _call(
        [
            "retro",
            "list",
            "--key",
            retro.key,
            "--state",
            "done",
            "--limit",
            str(LIST_LIMIT),
            "--json",
        ],
        timeout=CALL_TIMEOUT,
        max_bytes=LIST_MAX_BYTES,
    )
    _check_exit(listed, retro_id=retro_id, unknown_is_not_found=False)
    try:
        row = _row_of(_document(listed, max_bytes=LIST_MAX_BYTES), retro_id)
    except _Mismatch:
        raise _failed("session_audit_error") from None
    # No row: a done retro the list left out, or a retro deleted between the two calls (the list
    # is truncated, or show succeeded just before a delete). Both are retro_not_done.
    if row is None or row["state"] != "done":
        raise _not_done(retro_id)
    if row["superseded"] and not allow_superseded:
        raise _not_done(retro_id)
    return retro


@dataclass(frozen=True)
class Candidate:
    """What ``propose`` stores at row creation."""

    retro_id: str
    retro_key: str
    candidate_id: str
    snapshot: dict[str, Any]


def read_candidate(
    retro_id: str, candidate_id: str, *, allow_superseded: bool = False
) -> Candidate:
    """Step 4 in full: the retro checks, then the candidate (exit 10 when the retro has none)."""
    if idgrammar.CANDIDATE_RE.fullmatch(candidate_id) is None:
        raise ValueError("candidate_id must be c1 to c20")
    retro = read_retro(retro_id, allow_superseded=allow_superseded)
    snapshot = retro.snapshot(candidate_id)
    if snapshot is None:
        raise CliError("not_found", retro_id=retro_id, candidate_id=candidate_id)
    return Candidate(retro_id, retro.key, candidate_id, snapshot)


# --- scan's reads -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Listed:
    """The used fields of one ``retro list`` row (``scan`` decides supersession from them)."""

    id: str
    superseded: bool


def list_done() -> tuple[list[Listed], bool]:
    """``retro list --state done --limit 1000 --json`` for ``scan``: ``(rows, truncated)``, oldest
    first. The pinned document lists newest first, so the rows are reversed. A row that does not
    match the pinned shape (id, state, key, superseded) is ignored, so one bad row cannot stop the
    others; a document without ``retros`` and ``truncated`` is ``session_audit_error``. A repeated
    id keeps its first row.
    """
    listed = _call(
        ["retro", "list", "--state", "done", "--limit", str(LIST_LIMIT), "--json"],
        timeout=CALL_TIMEOUT,
        max_bytes=LIST_DONE_MAX_BYTES,
    )
    if listed.timed_out or listed.truncated or listed.returncode != 0:
        raise _failed("session_audit_error")
    try:
        document = _document(listed, max_bytes=LIST_DONE_MAX_BYTES, max_nodes=LIST_DONE_MAX_NODES)
        items = _array(_field(document, "retros"), 0, LIST_LIMIT)
        truncated = _field(document, "truncated")
        _need(isinstance(truncated, bool))
    except _Mismatch:
        raise _failed("session_audit_error") from None
    rows: list[Listed] = []
    seen: set[str] = set()
    for item in items:
        try:
            _need(isinstance(item, dict))
            state = _field(item, "state")
            _need(isinstance(state, str) and state == "done")
            _matching(_field(item, "key"), _SHA256)
            superseded = _field(item, "superseded")
            _need(isinstance(superseded, bool))
            retro_id = _matching(_field(item, "id"), idgrammar.RETRO_ID_RE)
        except _Mismatch:
            continue
        if retro_id in seen:
            continue
        seen.add(retro_id)
        rows.append(Listed(retro_id, superseded))
    rows.reverse()
    return rows, truncated


def show_done(retro_id: str) -> Retro:
    """``retro show`` alone, for ``scan`` (the list row already decided supersession).

    Exit 10 ``not_found`` for an unknown or deleted retro, ``retro_not_done`` for one that is not
    ``done`` any more, ``session_audit_error`` for every other failure.
    """
    if idgrammar.RETRO_ID_RE.fullmatch(retro_id) is None:
        raise ValueError("retro_id must be a full session-audit retro id")
    shown = _call(
        ["retro", "show", retro_id, "--json"], timeout=CALL_TIMEOUT, max_bytes=SHOW_MAX_BYTES
    )
    _check_exit(shown, retro_id=retro_id, unknown_is_not_found=True)
    try:
        found = _parse_show(_document(shown, max_bytes=SHOW_MAX_BYTES))
        _need(found.id == retro_id)
    except _Mismatch:
        raise _failed("session_audit_error") from None
    if found.state != "done":
        raise _not_done(retro_id)
    return found
