"""The documents claude-session prints, read through bounded parsers and checked by hand.

``docs/interface.md`` (Draft launch, claude-session fields read) is normative. Every document is
untrusted JSON: ``parse.parse_text`` bounds its size, depth and node count, and each reader below
checks exactly the fields the tool reads against the pinned schemas in
``schemas/pinned/claude-session/cli/`` (the tool has no runtime schema library; the tests compare
every reader with the schema files). Unknown extra fields are ignored; a field that is read and
has the wrong type, a value outside its closed set or a combination the schema's consistency
rules forbid is a ``DocError``.

A ``DocError`` carries fixed text only. Nothing a document says (its message, summary, reason or
detail text) is ever copied into an error, a log or a stored column.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Any

from . import parse

MAX_DOC_BYTES = 1024 * 1024
"""The most bytes of one document that is parsed (the gateway caps the call at the same size)."""
MAX_RUN = 1000
"""The proposal store keeps at most this many runs (``runs`` is 0 to 1000)."""
MAX_REQUIRED_ENV_NAMES = 256
MAX_NAME_LENGTH = 256
MAX_PATH_BYTES = 4096

SESSION_ID_RE = re.compile(r"cs-[a-z2-7]{8}", re.ASCII)
_SHA_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_ENV_NAME_RE = re.compile(r"[A-Za-z0-9_*?.\[\]-]{1,256}", re.ASCII)
_EXIT_REASON = re.compile(r"exit_[0-9]+", re.ASCII)
_SIGNAL_REASON = re.compile(r"signal_[a-z0-9]+", re.ASCII)

STATES = frozenset(
    {"starting", "working", "idle", "needs-input", "reported", "exited", "exited-unreported",
     "killed", "timeout", "lost", "not-started"}
)  # fmt: skip
LIVE_STATES = frozenset({"starting", "working", "idle", "needs-input", "reported"})
REPORT_STATUSES = ("done", "blocked", "needs-input", "failed")
LAUNCH_VALIDATION_REASONS = frozenset(
    {"claude_not_found", "sandbox_unavailable", "socket_path_too_long",
     "invalid_permission_profile", "unsafe_cwd", "unsafe_path", "unsafe_plugin_dir",
     "unsafe_read_dir", "plugin_dir_missing", "git_dir_changed", "no_git_cwd",
     "fork_cwd_unsupported", "tmpdir_unsafe", "session_dir_unsafe", "unsafe_claude_args",
     "unsafe_setting_sources", "claude_too_old"}
)  # fmt: skip
"""The pinned ``start_failure_end_reason``: what ``start`` reports as ``launch_failed``."""
LAUNCH_END_REASONS = (
    LAUNCH_VALIDATION_REASONS
    | {"hook_veto", "hook_escalate", "hook_timeout", "canceled", "never_adopted",
       "launch_interrupted", "config_invalid", "no_tty"}
)  # fmt: skip
SESSION_END_REASONS = frozenset(
    {"normal", "auto_exit", "user_exit", "forwarded_term", "forwarded_hup", "forwarded_int",
     "stopped", "timeout", "max_turns", "api_error", "no_result", "no_report", "result_rejected",
     "no_session_start", "wrapper_lost", "lost", "internal_error"}
)  # fmt: skip
ERROR_CODES = frozenset(
    {"usage", "not_found", "ambiguous", "refused", "launch_failed", "failed", "schema_newer",
     "internal"}
)  # fmt: skip
REFUSAL_REASONS = frozenset({"live", "tainted", "already_adopted", "expired"})

# outcome -> (exit code, state, phase, report status or None, end reasons: a set or a predicate)
_UNREPORTED_REASONS = frozenset(
    {"normal", "user_exit", "api_error", "no_result", "no_report", "result_rejected",
     "no_session_start"}
)  # fmt: skip


class DocError(Exception):
    """A document does not match the pinned schema (fixed text, never the document's text)."""


def _need(condition: bool) -> None:
    if not condition:
        raise DocError("A claude-session document does not match its schema.")


def load(text: str) -> Any:
    """Parse one document: bounded size, depth and node count (``DocError`` otherwise)."""
    try:
        return parse.parse_text("json", text, max_bytes=MAX_DOC_BYTES)
    except parse.ParseError:
        raise DocError("A claude-session document is not valid JSON.") from None


def _obj(value: object) -> dict[str, Any]:
    _need(isinstance(value, dict))
    assert isinstance(value, dict)
    return value


def _field(doc: dict[str, Any], key: str) -> Any:
    _need(key in doc)
    return doc[key]


def _int(value: object, low: int, high: int | None = None) -> int:
    _need(isinstance(value, int) and not isinstance(value, bool) and value >= low)
    assert isinstance(value, int)
    _need(high is None or value <= high)
    return value


def _bool(value: object) -> bool:
    _need(isinstance(value, bool))
    assert isinstance(value, bool)
    return value


def _str(value: object, *, null: bool = False) -> str | None:
    if value is None:
        _need(null)
        return None
    _need(isinstance(value, str))
    assert isinstance(value, str)
    return value


def _sid(value: object) -> str:
    text = _str(value)
    assert text is not None
    _need(SESSION_ID_RE.fullmatch(text) is not None)
    return text


def _run(value: object) -> int:
    return _int(value, 1, MAX_RUN)


def check_directory(value: object) -> str:
    """An absolute, normalized path with no NUL, at most ``MAX_PATH_BYTES`` bytes of UTF-8."""
    text = _str(value)
    assert text is not None
    _need(text.startswith("/") and "\x00" not in text and posixpath.normpath(text) == text)
    _need(text != "/" and not text.startswith("//"))
    try:
        _need(len(text.encode("utf-8")) <= MAX_PATH_BYTES)
    except UnicodeEncodeError:
        raise DocError("A claude-session document does not match its schema.") from None
    return text


# --- start ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Started:
    """``start --json``: the pending run and the argv that adopts it."""

    csession_id: str
    csession_dir: str
    argv: tuple[str, ...]
    run: int
    required_env_names: tuple[str, ...]


def parse_start(text: str) -> Started:
    """``start --json`` (pinned ``start.json``). The printed argv must be exactly
    ``[<absolute claude-session path>, exec, --session-id, <id>, --run, <run>]``."""
    doc = _obj(load(text))
    sid = _sid(_field(doc, "csession_id"))
    run = _run(_field(doc, "run"))
    directory = check_directory(_field(doc, "csession_dir"))
    argv = _field(doc, "argv")
    _need(isinstance(argv, list) and len(argv) == 6 and all(isinstance(a, str) for a in argv))
    first = argv[0]
    _need("\x00" not in first and first.startswith("/") and posixpath.normpath(first) == first)
    _need(posixpath.basename(first) == "claude-session")
    _need(argv[1:] == ["exec", "--session-id", sid, "--run", str(run)])
    names = _field(doc, "required_env_names")
    _need(isinstance(names, list) and len(names) <= MAX_REQUIRED_ENV_NAMES)
    for name in names:
        _need(isinstance(name, str) and _ENV_NAME_RE.fullmatch(name) is not None)
    _need(isinstance(_field(doc, "warnings"), list))
    return Started(sid, directory, tuple(argv), run, tuple(names))


# --- the error envelope -----------------------------------------------------------------------


@dataclass(frozen=True)
class Envelope:
    """``{"error": {...}}``: only the closed ``code`` and ``reason`` and, for ``launch_failed``,
    the session and run that ``start`` allocated."""

    code: str
    reason: str | None = None
    csession_id: str | None = None
    run: int | None = None
    end_reason: str | None = None


def parse_envelope(text: str) -> Envelope:
    """The error envelope (pinned ``error.json``), reading ``code``, ``reason`` (``refused``) and,
    for ``launch_failed``, ``csession_id``, ``run`` and ``end_reason``."""
    doc = _obj(load(text))
    err = _obj(_field(doc, "error"))
    code = _str(_field(err, "code"))
    _need(code in ERROR_CODES)
    assert code is not None
    reason = None
    if code == "refused":
        reason = _str(_field(err, "reason"))
        _need(reason in REFUSAL_REASONS)
    if code != "launch_failed":
        return Envelope(code, reason)
    sid = _sid(_field(err, "csession_id"))
    run = _run(_field(err, "run"))
    end_reason = _str(_field(err, "end_reason"))
    _need(end_reason in LAUNCH_VALIDATION_REASONS)
    _str(_field(err, "hint"), null=True)
    return Envelope(code, None, sid, run, end_reason)


# --- the outcome object -----------------------------------------------------------------------


@dataclass(frozen=True)
class Artifact:
    """A report's frozen artifact (the path is claude-session's own, to be opened safely)."""

    name: str
    path: str
    sha256: str
    size: int


def _artifact(value: object) -> Artifact | None:
    if value is None:
        return None
    obj = _obj(value)
    name = _str(_field(obj, "name"))
    path = check_directory(_field(obj, "path"))
    sha = _str(_field(obj, "sha256"))
    assert name is not None and sha is not None
    _need(_SHA_RE.fullmatch(sha) is not None and name != "" and "/" not in name)
    return Artifact(name, path, sha, _int(_field(obj, "size"), 0))


@dataclass(frozen=True)
class Report:
    status: str
    implicit: bool
    artifact: Artifact | None


def _report(value: object) -> Report | None:
    if value is None:
        return None
    obj = _obj(value)
    status = _str(_field(obj, "status"))
    _need(status in REPORT_STATUSES)
    assert status is not None
    implicit = _bool(_field(obj, "implicit"))
    _need(not implicit or status == "done")
    artifact = _artifact(_field(obj, "artifact"))
    _need(not implicit or (artifact is not None and artifact.name == "result.md"))
    return Report(status, implicit, artifact)


@dataclass(frozen=True)
class Rule:
    """The pinned schema's consistency rules for one outcome."""

    exit_code: int
    state: str
    phase: str
    report: str | None
    reasons: frozenset[str]
    patterns: tuple[re.Pattern[str], ...] = ()

    def allows(self, end_reason: str) -> bool:
        return end_reason in self.reasons or any(p.fullmatch(end_reason) for p in self.patterns)


_REPORT_PATTERNS = (_EXIT_REASON, _SIGNAL_REASON)
_KILLED_REASONS = frozenset(
    {"stopped", "internal_error", "forwarded_term", "forwarded_hup", "forwarded_int"}
)
_NOT_STARTED_REASONS = LAUNCH_VALIDATION_REASONS | {
    "canceled", "never_adopted", "launch_interrupted", "config_invalid", "no_tty",
}  # fmt: skip


def _reported(code: int, status: str) -> Rule:
    # a report outcome keeps its end_reason from the session tables (normal, auto_exit,
    # wrapper_lost, exit_<n>, a forwarded signal after the report, ...)
    return Rule(code, "exited", "session", status, SESSION_END_REASONS, _REPORT_PATTERNS)


RULES: dict[str, Rule] = {
    "done": _reported(0, "done"),
    "blocked": _reported(13, "blocked"),
    "needs-input": _reported(13, "needs-input"),
    "failed": _reported(18, "failed"),
    "exited-unreported": Rule(
        14, "exited-unreported", "session", None, _UNREPORTED_REASONS, (_EXIT_REASON,)
    ),
    "killed": Rule(15, "killed", "session", None, _KILLED_REASONS, (_SIGNAL_REASON,)),
    "timeout": Rule(16, "timeout", "session", None, frozenset({"timeout", "max_turns"})),
    "lost": Rule(17, "lost", "session", None, frozenset({"lost"})),
    "not-started": Rule(12, "not-started", "launch", None, _NOT_STARTED_REASONS),
    "vetoed": Rule(11, "not-started", "launch", None, frozenset({"hook_veto", "hook_timeout"})),
    "escalated": Rule(13, "not-started", "launch", None, frozenset({"hook_escalate"})),
}
"""The outcome -> exit code, final state, phase, report and end reason table of the pinned
``outcome.json`` (``outcome_rules`` and ``exit_code_rules``), written out once. A report outcome's
end reason is any session-phase end reason; ``auto_exit`` and ``wrapper_lost`` occur only there."""


def _end_reason(value: object) -> str:
    text = _str(value)
    assert text is not None
    _need(
        text in SESSION_END_REASONS
        or text in LAUNCH_END_REASONS
        or _EXIT_REASON.fullmatch(text) is not None
        or _SIGNAL_REASON.fullmatch(text) is not None
    )
    return text


@dataclass(frozen=True)
class Outcome:
    """The outcome object of ``exec`` and ``resume`` (pinned ``outcome.json#/$defs/outcome``)."""

    csession_id: str
    run: int
    phase: str
    outcome: str
    end_reason: str
    exit_code: int
    state: str
    report: Report | None


def check_outcome_fields(
    outcome: object, end_reason: object, state: object, phase: object, exit_code: object
) -> tuple[Rule, str, str, str, int]:
    """The pinned consistency rules of one outcome; returns ``(rule, outcome, end_reason,
    phase, exit_code)`` or raises ``DocError``."""
    name = _str(outcome)
    _need(name in RULES)
    assert name is not None
    rule = RULES[name]
    reason = _end_reason(end_reason)
    _need(rule.allows(reason))
    _need(_str(state) == rule.state and _str(phase) == rule.phase)
    code = _int(exit_code, 0, 255)
    _need(code == rule.exit_code)
    # auto_exit and wrapper_lost occur only with a report outcome
    _need(reason not in ("auto_exit", "wrapper_lost") or rule.report is not None)
    return rule, name, reason, rule.phase, code


def parse_outcome(text: str) -> Outcome:
    """An outcome object (``exec``, ``resume`` or the ``--outcome-file``), with the pinned
    consistency rules: the exit code, final state, phase, report and end reason of the outcome."""
    doc = _obj(load(text))
    sid = _sid(_field(doc, "csession_id"))
    run = _run(_field(doc, "run"))
    rule, name, reason, phase, code = check_outcome_fields(
        _field(doc, "outcome"), _field(doc, "end_reason"), _field(doc, "state"),
        _field(doc, "phase"), _field(doc, "exit_code"),
    )  # fmt: skip
    report = _report(_field(doc, "report"))
    if rule.report is None:
        _need(report is None)
    else:
        _need(report is not None and report.status == rule.report)
    return Outcome(sid, run, phase, name, reason, code, rule.state, report)


# --- status -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Status:
    """``status --json``: the fields the tool reads (see the interface, fields read)."""

    csession_id: str
    state: str
    current_run: int
    run: int
    mode: str
    sandbox_active: bool
    report: Report | None
    cost_usd: float | None
    num_turns: int | None
    outcome: str | None
    end_reason: str | None
    run_state: str
    labels: tuple[str, ...] = ()
    """The session's ``key=value`` labels, verbatim (the ownership check of recovery)."""
    csession_dir: str = ""


def parse_status(text: str) -> Status:
    """``status --json`` (pinned ``status.json``)."""
    doc = _obj(load(text))
    sid = _sid(_field(doc, "csession_id"))
    state = _str(_field(doc, "state"))
    _need(state in STATES)
    assert state is not None
    current = _run(_field(doc, "current_run"))
    run = _obj(_field(doc, "run"))
    number = _run(_field(run, "run"))
    mode = _str(_field(run, "mode"))
    _need(mode in ("interactive", "headless"))
    assert mode is not None
    active = _bool(_field(run, "sandbox_active"))
    report = _report(_field(run, "report"))
    cost = _field(run, "cost_usd")
    if cost is not None:
        _need(isinstance(cost, (int, float)) and not isinstance(cost, bool))
        _need(0 <= cost < float("inf"))
        cost = float(cost)
    turns = _field(run, "num_turns")
    if turns is not None:
        turns = _int(turns, 0, 9223372036854775807)
    run_state = _str(_field(run, "state"))
    _need(run_state in STATES)
    assert run_state is not None
    outcome = _str(_field(run, "outcome"), null=True)
    reason = _field(run, "end_reason")
    if outcome is None:
        _need(reason is None and run_state in LIVE_STATES)
        end_reason = None
    else:
        _need(outcome in RULES)
        end_reason = _end_reason(reason)
        _need(RULES[outcome].allows(end_reason) and run_state == RULES[outcome].state)
        _need(RULES[outcome].report is None or (report is not None and report.status == outcome))
        _need(RULES[outcome].report is not None or report is None)
    labels = _field(doc, "labels")
    _need(isinstance(labels, list) and all(isinstance(x, str) for x in labels))
    directory = check_directory(_field(doc, "csession_dir"))
    return Status(sid, state, current, number, mode, active, report, cost, turns, outcome,
                  end_reason, run_state, tuple(labels), directory)  # fmt: skip


# --- stop -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Stopped:
    """``stop --json`` (pinned ``stop.json``): whether the run is final when ``stop`` returns."""

    csession_id: str
    run: int
    ended: bool
    outcome: str | None


def parse_stop(text: str) -> Stopped:
    doc = _obj(load(text))
    sid = _sid(_field(doc, "csession_id"))
    run = _run(_field(doc, "run"))
    ended = _bool(_field(doc, "ended"))
    for key in ("already_final", "canceled", "dry_run", "recorded_by_stop"):
        _bool(_field(doc, key))
    state = _str(_field(doc, "state"))
    _need(state in STATES)
    code = _field(doc, "run_exit_code")
    outcome = _str(_field(doc, "outcome"), null=True)
    reason = _field(doc, "end_reason")
    signals = _field(doc, "signals")
    _need(isinstance(signals, list))
    if not ended:
        _need(state in LIVE_STATES and code is None and outcome is None and reason is None)
        return Stopped(sid, run, False, None)
    _need(state not in LIVE_STATES and outcome is not None)
    assert outcome is not None
    _need(outcome in RULES)
    check_outcome_fields(outcome, reason, state, RULES[outcome].phase, code)
    return Stopped(sid, run, True, outcome)


# --- forget -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Forgotten:
    """``forget <id> --json`` (pinned ``forget.json``): the one session it forgot. ``purged`` is
    ``None`` without ``--purge``; with it, whether the directories are gone (``False``: the
    session stays forgotten and claude-session's ``reconcile`` deletes them, and a retry of the
    command exits 10)."""

    csession_id: str
    purged: bool | None


def parse_forget(text: str) -> Forgotten:
    doc = _obj(load(text))
    _bool(_field(doc, "dry_run"))
    skipped = _field(doc, "skipped")
    _need(isinstance(skipped, list))
    forgotten = _field(doc, "forgotten")
    _need(isinstance(forgotten, list) and len(forgotten) == 1)
    entry = _obj(forgotten[0])
    sid = _sid(_field(entry, "csession_id"))
    for key in ("forgotten_at", "delete_after"):
        _str(_field(entry, key))
    purged = entry.get("purged")
    if purged is not None:
        _bool(purged)
    return Forgotten(sid, purged)
