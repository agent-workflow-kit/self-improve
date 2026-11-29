"""The condition table: closed enums match the schemas, and every row yields a valid envelope."""

from __future__ import annotations

import json
from typing import Any

import pytest

from self_improve import errors
from self_improve.errors import CONDITIONS, CliError

from .golden import Golden
from .schemacheck import SCHEMAS, assert_valid

DEFS = json.loads((SCHEMAS / "defs.json").read_text(encoding="utf-8"))["$defs"]

SAMPLES: dict[str, Any] = {
    "field": "--yes",
    "state": "rejected",
    "expected": ["ready"],
    "outcome": "killed",
    "proposal_id": "sp-abcdefgh",
    "rule": "old_not_found",
    "matches": ["sp-abcdefgh", "sp-abcdefgi"],
}


def raise_row(name: str) -> CliError:
    required = CONDITIONS[name].required
    return CliError(name, **{k: SAMPLES[k] for k in required if k in SAMPLES})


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
