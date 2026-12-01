"""The condition table: every documented failure as data, and the error envelope built from it.

``docs/interface.md`` (Exit codes) is the normative source. One ``Condition`` per row (a row with
several reasons is expanded to one condition per reason), each with its exit code, envelope
``code``, ``details.reason`` and the state the proposal ends in. Code raises ``CliError(name,
...)`` and never an exit code, a ``code`` or a reason of its own, so the table and the code cannot
drift: an unknown name or a missing required detail fails loudly (a bug, reported as ``internal``).

Messages are fixed strings of the tool. They never carry retro, model or file text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 10
EXIT_VETOED = 11
EXIT_FAILED = 12
EXIT_NEEDS_HUMAN = 13
EXIT_REFUSED = 20
EXIT_AMBIGUOUS = 21
EXIT_NOTHING_TO_DO = 22
EXIT_SIGNALS = {"SIGHUP": 129, "SIGINT": 130, "SIGTERM": 143}

MAX_MATCHES = 20

# The closed enums. tests/test_errors.py pins each one to schemas/defs.json.
STORED_FAILED_REASONS = (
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
)
"""Stored ``failed`` reasons: only those a draft or a write can produce."""

DRAFT_FAILURE_REASONS = (
    "session_not_started",
    "claude_session_error",
    "no_artifact",
    "artifact_invalid",
    "identity_mismatch",
    "marker_mismatch",
    "invalid_edit",
    "runner_lost",
    "write_failed",
)
"""The stored reasons that exit 12 (the others exit 11, 13 or 14 to 18)."""

UNAVAILABLE_REASONS = (
    "claude_session_missing",
    "claude_session_too_old",
    "session_audit_missing",
    "session_audit_too_old",
    "store_unwritable",
    "skill_not_found",
    "unsafe_plugin_dir",
    "launch_settings_mismatch",
    "session_audit_error",
    "crontab_unavailable",
    "sandbox_lowered",
)
"""A dependency or the store is unavailable (exit 12, no row or unchanged)."""

REFUSAL_STATES: dict[str, str] = {
    "refused_target": "refused",
    "plugin_cache": "refused",
    "not_ready": "unchanged",
    "stale": "stale",
    "plan_mismatch": "unchanged",
    "sensitive_not_allowed": "unchanged",
    "actor_not_human": "unchanged",
    "target_changed": "unchanged",
    "backup_expired": "unchanged",
    "session_gone": "unchanged",
    "too_large": "unchanged",
    "daily_limit": "no row",
    "already_running": "unchanged",
    "config_unsafe": "unchanged",
    "state_unsafe": "unchanged",
    "store_newer": "unchanged",
    "cron_block_malformed": "n/a",
    "retro_not_done": "no row",
    "declined": "unchanged",
    "revision_limit": "unchanged",
    "backup_corrupt": "unchanged",
}
"""Refusal reasons (exit 20) and the proposal state each leaves."""
REFUSAL_REASONS = tuple(REFUSAL_STATES)

SESSION_ENDED_EXITS: dict[str, int] = {
    "session_unreported": 14,
    "session_killed": 15,
    "session_timeout": 16,
    "session_lost": 17,
    "session_failed": 18,
}
NEEDS_HUMAN_REASONS = ("needs_human", "hook_escalated", "session_blocked", "session_needs_input")
NOTHING_TO_DO_REASONS = ("scan_disabled", "no_new_candidates", "no_candidates")

ENVELOPE_CODES = (
    "internal",
    "usage",
    "config_invalid",
    "not_found",
    "vetoed",
    "failed",
    "needs_human",
    "session_ended",
    "refused",
    "ambiguous",
    "nothing_to_do",
)

# A transient failure may succeed on a retry; a missing dependency, a bad file or a refusal
# will not until a person changes something.
RETRYABLE_REASONS = frozenset(
    {
        "session_not_started",
        "claude_session_error",
        "runner_lost",
        "write_failed",
        "session_audit_error",
        "crontab_unavailable",
        "store_unwritable",
    }
)

_FAILED_MESSAGES = {
    "session_not_started": "The drafting session did not start.",
    "claude_session_error": "claude-session failed.",
    "no_artifact": "The drafting session left no artifact.",
    "artifact_invalid": "The drafting artifact is invalid.",
    "identity_mismatch": "The drafting artifact does not match its request.",
    "marker_mismatch": "The drafting artifact does not carry the expected marker.",
    "invalid_edit": "The edit does not pass the integrity rules.",
    "runner_lost": "The drafting runner was lost.",
    "write_failed": "The target could not be written.",
    "claude_session_missing": "claude-session is not installed.",
    "claude_session_too_old": "claude-session is older than the minimum version.",
    "session_audit_missing": "session-audit is not installed.",
    "session_audit_too_old": "session-audit is older than the minimum version.",
    "store_unwritable": "The state store cannot be written.",
    "skill_not_found": "The drafting skill was not found.",
    "unsafe_plugin_dir": "A plugin directory is unsafe.",
    "launch_settings_mismatch": "The launch plan does not match the required settings.",
    "session_audit_error": "session-audit failed.",
    "crontab_unavailable": "The crontab is unavailable.",
    "sandbox_lowered": "The drafting sandbox is not required.",
}
_REFUSED_MESSAGES = {
    "refused_target": "The target is refused.",
    "plugin_cache": "The target is inside an installed plugin's cache.",
    "not_ready": "The proposal is not in a state this command accepts.",
    "stale": "The target changed since the proposal was drafted.",
    "plan_mismatch": "The plan differs from the expected plan.",
    "sensitive_not_allowed": "A sensitive target needs --allow-sensitive, and not with --yes.",
    "actor_not_human": "--yes needs a human actor.",
    "target_changed": "The target differs from the recorded post-image.",
    "backup_expired": "The pre-image was pruned.",
    "session_gone": "The drafting session was forgotten.",
    "too_large": "The rendered diff is too large.",
    "daily_limit": "The daily draft limit was reached.",
    "already_running": "Another process is working on this.",
    "config_unsafe": "The config is unsafe.",
    "state_unsafe": "The state directory is unsafe.",
    "store_newer": "The store was written by a newer version.",
    "cron_block_malformed": "The crontab block is malformed.",
    "retro_not_done": "The retro is not done or is superseded.",
    "declined": "The confirmation was declined.",
    "revision_limit": "The revision limit was reached.",
    "backup_corrupt": "The pre-image copy is corrupt.",
}
_NEEDS_HUMAN_MESSAGES = {
    "needs_human": "A person is needed: no terminal, or not the foreground job.",
    "hook_escalated": "A hook escalated to a person.",
    "session_blocked": "The drafting session reported blocked.",
    "session_needs_input": "The drafting session needs input.",
}
_SESSION_ENDED_MESSAGES = {
    "session_unreported": "The drafting session ended without a report.",
    "session_killed": "The drafting session was killed.",
    "session_timeout": "The drafting session timed out.",
    "session_lost": "The drafting session was lost.",
    "session_failed": "The drafting session failed.",
}
_NOTHING_MESSAGES = {
    "scan_disabled": "scan is not enabled.",
    "no_new_candidates": "There are no new candidates.",
    "no_candidates": "The retro has no candidates.",
}


@dataclass(frozen=True)
class Condition:
    """One row of the condition table."""

    name: str
    exit: int
    code: str
    reason: str | None
    state: str
    message: str
    required: tuple[str, ...] = ()
    """``details`` keys beyond ``reason`` that the interface requires for this row."""
    nullable: tuple[str, ...] = ()
    """Keys the caller must pass but may pass as ``None`` (then omitted from ``details``)."""


def _build() -> dict[str, Condition]:
    rows: list[Condition] = [
        Condition(
            "internal",
            EXIT_INTERNAL,
            "internal",
            None,
            "unchanged",
            "Internal error.",
        ),
        Condition(
            "usage",
            EXIT_USAGE,
            "usage",
            None,
            "unchanged",
            "Invalid usage.",
            ("field",),
        ),
        Condition(
            "usage.mode_unsupported",
            EXIT_USAGE,
            "usage",
            "mode_unsupported",
            "unchanged",
            "Only --mode headless is supported.",
        ),
        Condition(
            "config_invalid",
            EXIT_USAGE,
            "config_invalid",
            "config_invalid",
            "unchanged",
            "The config is invalid.",
            ("field",),
        ),
        Condition("not_found", EXIT_NOT_FOUND, "not_found", None, "unchanged", "Not found."),
        Condition(
            "not_found.already_in_state",
            EXIT_NOT_FOUND,
            "not_found",
            None,
            "unchanged",
            "Already in the requested state.",
            ("state",),
        ),
        Condition(
            "vetoed.hook_vetoed",
            EXIT_VETOED,
            "vetoed",
            "hook_vetoed",
            "failed on a first draft, otherwise unchanged",
            "A hook vetoed the action.",
        ),
        Condition(
            "ambiguous",
            21,
            "ambiguous",
            None,
            "unchanged",
            "The id prefix is ambiguous.",
            ("matches",),
        ),
    ]
    for reason in UNAVAILABLE_REASONS:
        rows.append(
            Condition(
                f"failed.{reason}",
                EXIT_FAILED,
                "failed",
                reason,
                "no row, or unchanged",
                _FAILED_MESSAGES[reason],
                ("retryable",),
            )
        )
    for reason in DRAFT_FAILURE_REASONS:
        rows.append(
            Condition(
                f"failed.{reason}",
                EXIT_FAILED,
                "failed",
                reason,
                "failed on a first draft or a write, unchanged on a revision",
                _FAILED_MESSAGES[reason],
                ("retryable", "rule") if reason == "invalid_edit" else ("retryable",),
            )
        )
    for reason in NEEDS_HUMAN_REASONS:
        state = {
            "needs_human": "unchanged",
            "hook_escalated": "failed on a first draft, otherwise unchanged",
            "session_blocked": "failed on a first draft, unchanged on a revision",
            "session_needs_input": "failed on a first draft, unchanged on a revision",
        }[reason]
        rows.append(
            Condition(
                f"needs_human.{reason}",
                EXIT_NEEDS_HUMAN,
                "needs_human",
                reason,
                state,
                _NEEDS_HUMAN_MESSAGES[reason],
            )
        )
    for reason, exit_code in SESSION_ENDED_EXITS.items():
        rows.append(
            Condition(
                f"session_ended.{reason}",
                exit_code,
                "session_ended",
                reason,
                "failed on a first draft, unchanged on a revision",
                _SESSION_ENDED_MESSAGES[reason],
                ("outcome", "proposal_id"),
            )
        )
    for reason, state in REFUSAL_STATES.items():
        extra: tuple[str, ...] = ()
        nullable: tuple[str, ...] = ()
        if reason == "not_ready":
            extra = ("state", "expected")
        elif reason == "refused_target":
            extra = ("rule",)
        elif reason == "plugin_cache":
            # A path under a marketplace directory has no plugin or version (interface.md).
            extra = ("source",)
            nullable = ("plugin", "version")
        rows.append(
            Condition(
                f"refused.{reason}",
                EXIT_REFUSED,
                "refused",
                reason,
                state,
                _REFUSED_MESSAGES[reason],
                extra,
                nullable,
            )
        )
    for reason in NOTHING_TO_DO_REASONS:
        rows.append(
            Condition(
                f"nothing_to_do.{reason}",
                EXIT_NOTHING_TO_DO,
                "nothing_to_do",
                reason,
                "unchanged",
                _NOTHING_MESSAGES[reason],
            )
        )
    table: dict[str, Condition] = {}
    for row in rows:
        if row.name in table:
            raise ValueError(f"duplicate condition {row.name}")
        table[row.name] = row
    return table


CONDITIONS: dict[str, Condition] = _build()


class CliError(Exception):
    """A documented failure: carries its condition, a fixed message and the closed details."""

    def __init__(self, name: str, message: str | None = None, **details: Any) -> None:
        condition = CONDITIONS[name]  # an unknown name is a bug: KeyError, reported as internal
        if "expected" in details and details["expected"] is not None:
            # ``details.expected`` is always an array of state names (interface.md): a bare
            # string or any other sequence is normalized here so no emitter can break the shape.
            expected = details["expected"]
            details["expected"] = [expected] if isinstance(expected, str) else list(expected)
        if condition.code == "failed" and "retryable" not in details:
            details["retryable"] = condition.reason in RETRYABLE_REASONS
        for key in condition.required:
            if details.get(key) is None:
                raise ValueError(f"condition {name} requires details.{key}")
        for key in condition.nullable:
            if key not in details:
                raise ValueError(f"condition {name} requires details.{key} (or None)")
        if condition.reason is not None:
            details = {"reason": condition.reason, **details}
        text = message if message is not None else condition.message
        if not 1 <= len(text) <= 2048:
            raise ValueError("message must be 1 to 2048 characters")
        super().__init__(text)
        self.condition = condition
        self.message = text
        self.details = {k: v for k, v in details.items() if v is not None}

    @property
    def exit_code(self) -> int:
        return self.condition.exit

    def body(self) -> dict[str, Any]:
        """The inner object: ``{"code", "message", "details"}``."""
        return {"code": self.condition.code, "message": self.message, "details": self.details}

    def envelope(self) -> dict[str, Any]:
        return {"error": self.body()}

    def text(self) -> str:
        """One line for standard error; every part is a fixed string, a closed enum or an id."""
        parts = []
        for key, value in self.details.items():
            if key == "reason" or isinstance(value, bool):
                continue
            shown = ",".join(map(str, value)) if isinstance(value, list) else str(value)
            parts.append(f"{key}={shown}")
        reason = self.details.get("reason")
        head = f"{self.condition.code}: {reason}" if reason else self.condition.code
        suffix = f" [{head}{'; ' + ', '.join(parts) if parts else ''}]"
        return f"{self.message}{suffix}"


def usage(field: str, message: str | None = None) -> CliError:
    """A usage error (exit 2) naming the flag, argument or key at fault, never its value."""
    return CliError("usage", message or f"Invalid value for {field}.", field=field)


def ambiguous(prefix_matches: list[str]) -> CliError:
    """Exit 21; ``details.matches`` lists at most 20 ids, sorted."""
    return CliError("ambiguous", matches=sorted(prefix_matches)[:MAX_MATCHES])
