"""The condition table: closed enums match the schemas, and every row yields a valid envelope."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from self_improve import errors
from self_improve.errors import CONDITIONS, CliError

from .golden import Golden
from .schemacheck import SCHEMAS, assert_valid

INTERFACE = SCHEMAS.parent / "docs" / "interface.md"

DEFS = json.loads((SCHEMAS / "defs.json").read_text(encoding="utf-8"))["$defs"]

SAMPLES: dict[str, Any] = {
    "field": "--yes",
    "state": "rejected",
    "expected": ["ready"],
    "outcome": "killed",
    "proposal_id": "sp-abcdefgh",
    "rule": "old_not_found",
    "matches": ["sp-abcdefgh", "sp-abcdefgi"],
    "source": "~/.claude/plugins/marketplaces/m",
    "plugin": "p",
    "version": "1.0.0",
}


def raise_row(name: str) -> CliError:
    row = CONDITIONS[name]
    return CliError(name, **{k: SAMPLES[k] for k in (*row.required, *row.nullable) if k in SAMPLES})


def test_stored_failed_reasons_match_the_schema() -> None:
    assert set(errors.STORED_FAILED_REASONS) == set(DEFS["reason"]["enum"]) - {
        "refused_target",
        "plugin_cache",
        "user",
        "superseded",
        "expired",
    }


def test_exit12_reasons_match_the_schema() -> None:
    both = set(errors.UNAVAILABLE_REASONS) | set(errors.DRAFT_FAILURE_REASONS)
    assert both == set(DEFS["exit12_reason"]["enum"])
    assert not set(errors.UNAVAILABLE_REASONS) & set(errors.DRAFT_FAILURE_REASONS)


def test_refusal_reasons_match_the_schema() -> None:
    assert set(errors.REFUSAL_REASONS) == set(DEFS["refusal_reason"]["enum"])


def test_envelope_codes_match_the_schema() -> None:
    assert set(errors.ENVELOPE_CODES) == set(DEFS["error"]["properties"]["code"]["enum"])


def test_every_condition_reason_is_in_the_error_reason_enum() -> None:
    allowed = set(DEFS["error"]["properties"]["details"]["properties"]["reason"]["enum"])
    for row in CONDITIONS.values():
        assert row.reason is None or row.reason in allowed, row.name


@pytest.mark.parametrize("name", sorted(CONDITIONS))
def test_each_row_produces_an_envelope_valid_against_the_schema(name: str) -> None:
    error = raise_row(name)
    assert_valid(error.envelope(), "cli/error.json")
    row = CONDITIONS[name]
    body = error.envelope()["error"]
    assert body["code"] == row.code
    assert body["details"].get("reason") == row.reason
    assert error.exit_code == row.exit


UNCHANGED = "unchanged"
FIRST_OR_WRITE = "failed on a first draft or a write, unchanged on a revision"
FIRST_DRAFT_FAILED = "failed on a first draft, unchanged on a revision"
HOOK_STATE = "failed on a first draft, otherwise unchanged"

# Independent of errors.py: transcribed from docs/interface.md (Exit codes, the condition table,
# Refusal reasons). name -> (exit, envelope code, details.reason, resulting state).
EXPECTED: dict[str, tuple[int, str, str | None, str]] = {
    "internal": (1, "internal", None, UNCHANGED),
    "usage": (2, "usage", None, UNCHANGED),
    "usage.mode_unsupported": (2, "usage", "mode_unsupported", UNCHANGED),
    "config_invalid": (2, "config_invalid", "config_invalid", UNCHANGED),
    "not_found": (10, "not_found", None, UNCHANGED),
    "not_found.already_in_state": (10, "not_found", None, UNCHANGED),
    "vetoed.hook_vetoed": (11, "vetoed", "hook_vetoed", HOOK_STATE),
    "ambiguous": (21, "ambiguous", None, UNCHANGED),
    **{
        f"failed.{r}": (12, "failed", r, "no row, or unchanged")
        for r in (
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
    },
    **{
        f"failed.{r}": (12, "failed", r, FIRST_OR_WRITE)
        for r in (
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
    },
    "needs_human.needs_human": (13, "needs_human", "needs_human", UNCHANGED),
    "needs_human.hook_escalated": (13, "needs_human", "hook_escalated", HOOK_STATE),
    "needs_human.session_blocked": (13, "needs_human", "session_blocked", FIRST_DRAFT_FAILED),
    "needs_human.session_needs_input": (
        13,
        "needs_human",
        "session_needs_input",
        FIRST_DRAFT_FAILED,
    ),  # fmt: skip
    "session_ended.session_unreported": (
        14,
        "session_ended",
        "session_unreported",
        FIRST_DRAFT_FAILED,
    ),  # fmt: skip
    "session_ended.session_killed": (15, "session_ended", "session_killed", FIRST_DRAFT_FAILED),
    "session_ended.session_timeout": (16, "session_ended", "session_timeout", FIRST_DRAFT_FAILED),
    "session_ended.session_lost": (17, "session_ended", "session_lost", FIRST_DRAFT_FAILED),
    "session_ended.session_failed": (18, "session_ended", "session_failed", FIRST_DRAFT_FAILED),
    **{
        f"refused.{r}": (20, "refused", r, state)
        for r, state in {
            "refused_target": "refused",
            "plugin_cache": "refused",
            "not_ready": UNCHANGED,
            "stale": "stale",
            "plan_mismatch": UNCHANGED,
            "sensitive_not_allowed": UNCHANGED,
            "actor_not_human": UNCHANGED,
            "target_changed": UNCHANGED,
            "backup_expired": UNCHANGED,
            "backup_corrupt": UNCHANGED,
            "session_gone": UNCHANGED,
            "revision_limit": UNCHANGED,
            "too_large": UNCHANGED,
            "daily_limit": "no row",
            "already_running": UNCHANGED,
            "config_unsafe": UNCHANGED,
            "state_unsafe": UNCHANGED,
            "store_newer": UNCHANGED,
            "cron_block_malformed": "n/a",
            "retro_not_done": "no row",
            "declined": UNCHANGED,
        }.items()
    },
    **{
        f"nothing_to_do.{r}": (22, "nothing_to_do", r, UNCHANGED)
        for r in ("scan_disabled", "no_new_candidates", "no_candidates")
    },
}


def test_the_condition_table_equals_the_documented_one() -> None:
    assert set(CONDITIONS) == set(EXPECTED)
    for name, row in CONDITIONS.items():
        assert (row.exit, row.code, row.reason, row.state) == EXPECTED[name], name


def test_refusal_details_documented_as_required_are_enforced() -> None:
    with pytest.raises(ValueError, match="rule"):
        CliError("refused.refused_target")
    with pytest.raises(ValueError, match="source"):
        CliError("refused.plugin_cache", plugin="p", version="1")
    with pytest.raises(ValueError, match="plugin"):
        CliError("refused.plugin_cache", source="s")
    # A marketplace path has no plugin or version: passing None is allowed and they are omitted.
    error = CliError("refused.plugin_cache", plugin=None, version=None, source="s")
    assert error.details == {"reason": "plugin_cache", "source": "s"}
    assert_valid(error.envelope(), "cli/error.json")


def test_retryable_set_matches_the_interface_document() -> None:
    text = INTERFACE.read_text(encoding="utf-8")
    line = next(
        ln for ln in text.splitlines() if ln.startswith("`details.retryable` (exit 12 only)")
    )
    true_part = line.split("`false`")[0]
    documented = set(re.findall(r"`([a-z_]+)`", true_part)) - {"details", "true", "retryable"}
    assert documented == set(errors.RETRYABLE_REASONS)
    assert "(exit 12 only)" in line


@pytest.mark.parametrize(
    ("name", "exit_code"),
    [
        ("internal", 1),
        ("usage", 2),
        ("usage.mode_unsupported", 2),
        ("config_invalid", 2),
        ("not_found", 10),
        ("not_found.already_in_state", 10),
        ("vetoed.hook_vetoed", 11),
        ("failed.claude_session_missing", 12),
        ("failed.write_failed", 12),
        ("needs_human.hook_escalated", 13),
        ("session_ended.session_unreported", 14),
        ("session_ended.session_killed", 15),
        ("session_ended.session_timeout", 16),
        ("session_ended.session_lost", 17),
        ("session_ended.session_failed", 18),
        ("refused.declined", 20),
        ("ambiguous", 21),
        ("nothing_to_do.scan_disabled", 22),
    ],
)
def test_exit_codes(name: str, exit_code: int) -> None:
    assert CONDITIONS[name].exit == exit_code


def test_every_documented_reason_has_a_row() -> None:
    names = set(CONDITIONS)
    for reason in (*errors.UNAVAILABLE_REASONS, *errors.DRAFT_FAILURE_REASONS):
        assert f"failed.{reason}" in names
    for reason in errors.REFUSAL_REASONS:
        assert f"refused.{reason}" in names
    for reason in errors.NEEDS_HUMAN_REASONS:
        assert f"needs_human.{reason}" in names
    for reason in errors.NOTHING_TO_DO_REASONS:
        assert f"nothing_to_do.{reason}" in names
    for reason in errors.SESSION_ENDED_EXITS:
        assert f"session_ended.{reason}" in names


def test_unknown_condition_is_a_bug_not_an_exit_code() -> None:
    with pytest.raises(KeyError):
        CliError("nope")


def test_missing_required_detail_is_refused() -> None:
    with pytest.raises(ValueError, match="field"):
        CliError("usage")
    with pytest.raises(ValueError, match="state"):
        CliError("refused.not_ready")


def test_a_bare_string_expected_state_is_emitted_as_an_array() -> None:
    from . import schemacheck

    error = CliError("refused.not_ready", state="applied", expected="ready")
    assert error.details["expected"] == ["ready"]
    schemacheck.assert_valid(error.envelope(), "cli/error.json")
    several = CliError("refused.not_ready", state="applied", expected=("ready", "failed"))
    assert several.details["expected"] == ["ready", "failed"]
    schemacheck.assert_valid(several.envelope(), "cli/error.json")


def test_failed_rows_carry_retryable() -> None:
    assert CliError("failed.runner_lost").details["retryable"] is True
    assert CliError("failed.claude_session_missing").details["retryable"] is False


def test_matches_are_sorted_and_capped_at_twenty() -> None:
    ids = [f"sp-aaaa{c}{d}" for c in "abcdefg" for d in "abcdefg"]
    error = errors.ambiguous(list(reversed(ids)))
    matches = error.details["matches"]
    assert len(matches) == 20
    assert matches == sorted(ids)[:20]
    assert_valid(error.envelope(), "cli/error.json")


def test_none_details_are_dropped() -> None:
    error = CliError("refused.stale", state=None)
    assert error.details == {"reason": "stale"}


def test_message_is_bounded() -> None:
    with pytest.raises(ValueError):
        CliError("internal", "")
    with pytest.raises(ValueError):
        CliError("internal", "x" * 2049)


def test_golden_error_envelope(golden: Golden) -> None:
    error = CliError("refused.not_ready", state="applied", expected=["ready"])
    golden.check_json("error_envelope.json", error.envelope())
    golden.check_json("error_envelope_usage.json", errors.usage("--target").envelope())
