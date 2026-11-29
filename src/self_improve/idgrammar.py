"""Argument grammars: each function is an argparse ``type=`` that raises a usage error naming the
flag (never echoing the value) and returns the value unchanged when it is well formed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from . import gateway, targets
from .errors import CliError, ambiguous, usage

PROPOSAL_ID_RE = re.compile(r"sp-[a-z2-7]{8}")
PROPOSAL_PREFIX_RE = re.compile(r"sp-[a-z2-7]{4,8}")
RETRO_ID_RE = re.compile(r"ra-[a-z2-7]{8}")
CANDIDATE_RE = re.compile(r"c([1-9]|1[0-9]|20)")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}")
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}=[A-Za-z0-9._:/#@+=,-]{0,256}")
ACTOR_RE = re.compile(r"(human|auto):[A-Za-z0-9._@/-]{1,64}")
DECISION_ID_RE = re.compile(r"[A-Za-z0-9._:/@-]{1,128}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
SKILL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}:[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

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
SCAN_MINUTES = frozenset({5, 6, 10, 12, 15, 20, 30})
SCAN_HOURS = frozenset({1, 2, 3, 4, 6, 8, 12, 24})
ID_PREFIX_MIN = 4

# ``re.fullmatch`` with these patterns: a trailing newline can never slip through.


def pattern_arg(field: str, regex: re.Pattern[str]) -> Callable[[str], str]:
    def check(value: str) -> str:
        if regex.fullmatch(value) is None:
            raise usage(field)
        return value

    return check


proposal_id_arg = pattern_arg("PROPOSAL_ID", PROPOSAL_PREFIX_RE)
retro_id_arg = pattern_arg("RETRO_ID", RETRO_ID_RE)
retro_filter_arg = pattern_arg("--retro", RETRO_ID_RE)
candidate_arg = pattern_arg("--candidate", CANDIDATE_RE)
model_arg = pattern_arg("--model", MODEL_RE)
skill_arg = pattern_arg("--skill", SKILL_RE)
label_arg = pattern_arg("--label", LABEL_RE)
actor_arg = pattern_arg("--actor", ACTOR_RE)
decision_id_arg = pattern_arg("--decision-id", DECISION_ID_RE)
expect_plan_arg = pattern_arg("--expect-plan", SHA256_RE)


def state_arg(value: str) -> str:
    if value not in STATES:
        raise usage("--state")
    return value


def mode_arg(value: str) -> str:
    if value == "interactive":
        raise CliError("usage.mode_unsupported", field="--mode")
    if value != "headless":
        raise usage("--mode")
    return value


def int_range_arg(field: str, low: int, high: int) -> Callable[[str], int]:
    def check(value: str) -> int:
        if re.fullmatch(r"[0-9]{1,6}", value) is None or not low <= int(value) <= high:
            raise usage(field)
        return int(value)

    return check


def scan_every_arg(value: str) -> str:
    """session-audit's grammar: ``<n>m``, ``<n>h``, ``60m`` as ``1h``, or bare minutes (not 60)."""
    match = re.fullmatch(r"([0-9]{1,3})([mh]?)", value)
    if match is None:
        raise usage("--scan-every")
    n, unit = int(match.group(1)), match.group(2)
    ok = (
        (unit == "m" and (n in SCAN_MINUTES or n == 60))
        or (unit == "h" and n in SCAN_HOURS)
        or (unit == "" and n in SCAN_MINUTES)
    )
    if not ok:
        raise usage("--scan-every")
    return value


def env_file_arg(value: str) -> str:
    """Lexical part only; ownership and mode checks belong to the cron command."""
    if not value.startswith("/") or any(c in value for c in ("%", "\n", "\x00")):
        raise usage("--env-file")
    # TODO(#39): the file checks (regular, owned, not group/other-writable, no symlink).
    return value


def path_arg(field: str) -> Callable[[str], str]:
    """A path flag, returned absolute and lexically normal (``targets.normalize_path``).

    A relative path is joined to the working directory and a leading ``~`` is the
    password-database home; anything not normalizable is a usage error naming the flag.
    """

    def check(value: str) -> str:
        if not value:
            raise usage(field)
        try:
            if value.startswith("/"):  # needs neither the home nor the working directory
                return targets.normalize_path(value, home="", cwd="")
            home = gateway.home_dir() if value.startswith("~") else ""
            cwd = "" if value.startswith("~") else gateway.cwd()
            return targets.normalize_path(value, home=home, cwd=cwd)
        except (targets.PathError, gateway.GatewayError):
            raise usage(field) from None

    return check


def prompt_file_arg(value: str) -> str:
    """``PATH`` or ``-`` for standard input."""
    if not value:
        raise usage("--prompt-file")
    return value


def resolve_proposal_ref(ref: str, known: Iterable[str]) -> str:
    """Map a full id or a prefix of at least 4 characters after ``sp-`` to one stored id.

    No match is exit 10; more than one is exit 21 with at most 20 ids. (Ids are all 11
    characters, so a full id can only match itself.)
    """
    if PROPOSAL_PREFIX_RE.fullmatch(ref) is None:
        raise usage("PROPOSAL_ID")
    matches = sorted({i for i in known if i.startswith(ref)})
    if not matches:
        raise CliError("not_found", "No such proposal.")
    if len(matches) > 1:
        raise ambiguous(matches)
    return matches[0]
