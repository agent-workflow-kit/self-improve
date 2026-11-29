"""Read a stored retro through ``session-audit`` and build the candidate snapshot.

The only reader of retros in this tool (``propose`` and ``scan`` call it; every later command
works from the snapshot stored on the proposal row and never reaches session-audit). Two calls
decide the outcome, each with a 60 s timeout (docs/interface.md, Order of checks, step 4):

1. ``retro show RETRO_ID --json``: the retro, its ``key``, findings and candidates;
2. ``retro list --key <key> --state done --limit 1000 --json``: supersession is read from the
   row whose ``id`` equals the retro id, never from ``retro show``.

The used fields of both documents are validated here against the constraints of the pinned
copies in ``schemas/pinned/`` (``tests/test_retro.py`` cross-checks this validator against
those schemas); every other field is ignored. Everything session-audit prints is untrusted
text: failures report fixed messages and closed details, never its output.

All subprocess work goes through ``gateway.run`` (called as an attribute so tests can patch it).
The environment is inherited: session-audit finds its own store and config through it, and no
untrusted text is ever placed in argv or env.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import gateway, idgrammar, parse
from .errors import CliError

PROGRAM = "session-audit"
MIN_VERSION: tuple[int, int, int] = (0, 1, 0)
"""The first release that ships ``retro show --json`` (the constant is 0.1.0 until it ships)."""
CALL_TIMEOUT = 60.0
VERSION_TIMEOUT = 15.0
SHOW_MAX_BYTES = 2 * 1024 * 1024
LIST_MAX_BYTES = 4 * 1024 * 1024
VERSION_MAX_BYTES = 4096
LIST_LIMIT = 1000

TITLE_MAX = 120
DETAIL_MAX = 1500
FINDINGS_MAX = 50
CANDIDATES_MAX = 20
SESSIONS_MAX = 500

_VERSION_RE = re.compile(
    r"session-audit (\d+)\.(\d+)\.(\d+)(?:[-+.][0-9A-Za-z.+-]{0,64})?\Z", re.ASCII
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


def _document(result: gateway.CallResult, *, max_bytes: int) -> dict[str, Any]:
    """The JSON object a successful call printed, or ``session_audit_error``."""
    if not result.ok or not result.stdout.strip():
        raise _failed("session_audit_error")
    try:
        document = parse.parse_text("json", result.stdout, max_bytes=max_bytes)
    except parse.ParseError:
        raise _failed("session_audit_error") from None
    if not isinstance(document, dict):
        raise _failed("session_audit_error")
    return document


def _check_exit(result: gateway.CallResult, *, retro_id: str, unknown_is_not_found: bool) -> None:
    """Map a nonzero exit of ``retro show`` or ``retro list`` before the output is read.

    Exit 10 of ``retro show`` is an unknown (or deleted, or unreadable) retro. Exit 2 means the
    program rejected a well-formed call: a release without ``retro show --json``.
    """
    if result.timed_out or result.truncated or result.returncode == 0:
        return
    if result.returncode == 10 and unknown_is_not_found:
        raise CliError("not_found", retro_id=retro_id)
    if result.returncode == 2:
        raise _failed("session_audit_too_old")
    raise _failed("session_audit_error")


# --- validation of the used fields ------------------------------------------------------------


def _need(condition: bool) -> None:
    if not condition:
        raise _Mismatch


def _text(value: object, maximum: int) -> str:
    _need(isinstance(value, str) and 1 <= len(value) <= maximum)
    assert isinstance(value, str)
    return value


def _matching(value: object, pattern: re.Pattern[str]) -> str:
    _need(isinstance(value, str) and pattern.fullmatch(value) is not None)
    assert isinstance(value, str)
    return value


def _array(value: object, low: int, high: int) -> list[Any]:
    _need(isinstance(value, list) and low <= len(value) <= high)
    assert isinstance(value, list)
    return value


def _unique_ids(items: list[Any], pattern: re.Pattern[str]) -> list[str]:
    ids = [_matching(item, pattern) for item in items]
    _need(len(set(ids)) == len(ids))
    return ids


def _field(obj: dict[str, Any], name: str) -> Any:
    _need(name in obj)
    return obj[name]


def _finding(item: object) -> dict[str, str]:
    _need(isinstance(item, dict))
    assert isinstance(item, dict)
    return {
        "id": _matching(_field(item, "id"), _FINDING_ID),
        "title": _text(_field(item, "title"), TITLE_MAX),
        "detail": _text(_field(item, "detail"), DETAIL_MAX),
    }


def _candidate(item: object) -> dict[str, Any]:
    _need(isinstance(item, dict))
    assert isinstance(item, dict)
    target_class = _field(item, "target_class")
    _need(isinstance(target_class, str) and target_class in _TARGET_CLASSES)
    risk = _field(item, "risk")
    _need(isinstance(risk, str) and risk in _RISKS)
    return {
        "id": _matching(_field(item, "id"), _CANDIDATE_ID),
        "target_class": target_class,
        "target_hint": _text(_field(item, "target_hint"), 200),
        "proposal": _text(_field(item, "proposal"), DETAIL_MAX),
        "findings": _unique_ids(_array(_field(item, "findings"), 1, FINDINGS_MAX), _FINDING_ID),
        "risk": risk,
        "sessions": _unique_ids(_array(_field(item, "sessions"), 0, SESSIONS_MAX), _SESSION_REF),
    }


@dataclass(frozen=True)
class Retro:
    """The validated used fields of one ``retro show`` document."""

    id: str
    state: str
    key: str
    findings: dict[str, dict[str, str]]
    candidates: dict[str, dict[str, Any]]

    def snapshot(self, candidate_id: str) -> dict[str, Any] | None:
        """The candidate snapshot (``candidate_snapshot`` in schemas/defs.json), or ``None``."""
        candidate = self.candidates.get(candidate_id)
        if candidate is None:
            return None
        return build_snapshot(candidate, self.findings)


def _parse_show(document: dict[str, Any]) -> Retro:
    state = _field(document, "state")
    _need(isinstance(state, str) and state in _STATES)
    findings: dict[str, dict[str, str]] = {}
    for item in _array(_field(document, "findings"), 0, FINDINGS_MAX):
        finding = _finding(item)
        _need(finding["id"] not in findings)
        findings[finding["id"]] = finding
    candidates: dict[str, dict[str, Any]] = {}
    for item in _array(_field(document, "candidates"), 0, CANDIDATES_MAX):
        candidate = _candidate(item)
        _need(candidate["id"] not in candidates)
        candidates[candidate["id"]] = candidate
    return Retro(
        id=_matching(_field(document, "id"), idgrammar.RETRO_ID_RE),
        state=state,
        key=_matching(_field(document, "key"), _SHA256),
        findings=findings,
        candidates=candidates,
    )


def _row_of(document: dict[str, Any], retro_id: str) -> dict[str, Any] | None:
    """The one validated ``retro list`` row for ``retro_id`` (``None`` when there is none).

    Other rows are ignored, valid or not: only the row that decides the outcome is checked.
    """
    rows = _array(_field(document, "retros"), 0, LIST_LIMIT)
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


# --- the snapshot -----------------------------------------------------------------------------


def build_snapshot(
    candidate: dict[str, Any], findings: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """The stored candidate: its fields plus the cited findings copied as ``{id, title, detail}``.

    ``title`` is cut to 120 and ``detail`` to 1500 characters, at most 50 findings are kept, and
    a cited finding that the retro does not have is stored with null title and detail (shown as
    "missing"). ``risk`` and ``sessions`` are the tool-written values; they are copied as read.
    """
    cited: list[dict[str, str | None]] = []
    for finding_id in candidate["findings"][:FINDINGS_MAX]:
        found = findings.get(finding_id)
        cited.append(
            {
                "id": finding_id,
                "title": None if found is None else found["title"][:TITLE_MAX],
                "detail": None if found is None else found["detail"][:DETAIL_MAX],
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
