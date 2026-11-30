"""``show``: the Proposal object and the review view of one stored proposal.

Read-only. The stored row gives everything except the diff, which needs the pre-image: the live
target is read through the safe open and used only when its hash is the stored ``pre_sha256`` (a
changed, missing or refused target shows no diff; the caller says so on standard error). The
pairs are re-applied by ``edit.apply_pairs`` in ``accept`` mode (integrity rules only), so a
tampered pair set shows no diff either.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import (
    config,
    draft,
    edit,
    errors,
    gateway,
    hunks,
    idgrammar,
    parse,
    proposals,
    render,
    secrets,
    targets,
)
from .errors import CliError

_PATH = re.compile(r"/[^\x00]{0,4095}")
_CSESSION = re.compile(r"cs-[a-z2-7]{8}")
_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z")
_RULE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAX_SIZE = 4_294_967_296
_MAX_DIFF_LINES = 1_000_000
"""``display.max_lines`` at its schema maximum: the re-apply never refuses a long diff (the view
cuts it, marked); the hunk-line limit and the pair-count precheck still apply."""

REASONS = ("refused", "missing", "changed", "pairs_invalid", "secret", "too_long")
NOTES = {
    "refused": "The diff is not shown: the target is refused.",
    "missing": "The diff is not shown: the target is missing or unreadable.",
    "changed": "The diff is not shown: the target is not the recorded pre-image.",
    "pairs_invalid": "The diff is not shown: the stored edit does not apply to the target.",
    "secret": "The diff is not shown: the stored edit holds a secret-shaped value.",
    "too_long": "The diff is not shown: it has a line over the hunk line limit.",
}
"""Fixed note texts, one per reason: never the path, a pair or any file content."""

_MISSING_RULES = ("missing", "not_directory", "unreadable")
_OUTPUT_WARNINGS = (
    *render.WARNINGS,
    "recovery_pending",
    "recovery_busy",
    "config_unsafe",
)
"""``schemas/defs.json#/$defs/output_warning``: proposal warnings and command-level ones."""
_ALL_REASONS = (
    *errors.STORED_FAILED_REASONS,
    *proposals.REFUSED_REASONS,
    *proposals.REJECTED_REASONS,
)


@dataclass(frozen=True)
class DiffInfo:
    diff: hunks.Diff
    warnings: tuple[str, ...]


def _runtime_roots(cfg: config.Config) -> list[str]:
    return [draft.bundled_plugin_dir(), *cfg.get("draft.plugin_dirs")]


def pre_image_diff(
    p: proposals.Proposal, replacements: list[Any], cfg: config.Config
) -> tuple[DiffInfo | None, str | None]:
    """The diff of the stored pairs against the live target and the reason it is absent.

    ``(None, None)``: nothing to show (no pairs, or no target). ``(None, reason)``: ``reason`` is
    one of ``REASONS``. The tier is derived again from the path and the config (a stored tier is
    never trusted to allow a read); a refused path is never opened.
    """
    d = p.data
    if not replacements or d["target_path"] is None:
        return None, None
    path = str(d["target_path"])
    if d["pre_sha256"] is None:
        return None, "pairs_invalid"
    if d["tier"] == "refused" or targets.path_error(path) is not None:
        return None, "refused"
    limits = edit.EditLimits(
        max_pairs=cfg.get("limits.max_pairs"),
        new_text_max_bytes=cfg.get("limits.new_text_max_bytes"),
        target_max_bytes=cfg.get("limits.target_max_bytes"),
        max_changed_ratio=cfg.get("limits.max_changed_ratio"),
        max_diff_lines=_MAX_DIFF_LINES,
    )
    home = gateway.home_dir()
    runtime = _runtime_roots(cfg)
    xdg = os.environ.get("XDG_STATE_HOME")
    try:
        decision = targets.decide_tier(
            path,
            home=home,
            executable=False,
            runtime_refused=runtime,
            xdg_state_home=xdg,
            refuse=cfg.get("refuse_paths"),
            sensitive=cfg.get("sensitive_paths"),
            ordinary=cfg.get("ordinary_paths"),
        )
        if decision.tier == "refused":
            return None, "refused"
        roots = targets.identity_roots(
            home=home,
            runtime_refused=runtime,
            xdg_state_home=xdg,
            refuse=cfg.get("refuse_paths"),
            sensitive=cfg.get("sensitive_paths"),
        )
        opened = targets.safe_open(path, max_bytes=limits.target_max_bytes, roots=roots)
        if targets.escalate(decision, opened.identity_tier).tier == "refused":
            return None, "refused"
        if opened.identity.sha256 != d["pre_sha256"]:
            return None, "changed"
        result = edit.apply_pairs(
            opened.data,
            [(r["old"], r["new"]) for r in replacements],
            name=path.rsplit("/", 1)[-1],
            limits=limits,
            env={},
            mask_env=cfg.get("redaction.mask_env"),
            home=home,
            mode="accept",
            expected_post_sha256=d["post_sha256"],
            budget=parse.ParseBudget(),
        )
    except CliError as exc:
        return None, "missing" if exc.details.get("rule") in _MISSING_RULES else "refused"
    except targets.PathError:
        return None, "refused"
    except edit.InvalidEdit as exc:
        if exc.rule == secrets.RULE:
            return None, "secret"
        return None, "too_long" if exc.rule == "diff_too_long" else "pairs_invalid"
    except (edit.TargetRefused, ValueError):
        return None, "pairs_invalid"
    names = list(result.warnings)
    if result.trust_key_changed:
        names.append("trust_key_changed")
    return DiffInfo(result.diff, tuple(names)), None


def _int(v: object, low: int = 0, high: int | None = None) -> bool:
    """A JSON integer (``3.0`` is one, as in JSON Schema) within bounds; never a bool."""
    if isinstance(v, bool):
        return False
    if isinstance(v, float):
        if not v.is_integer():
            return False
    elif not isinstance(v, int):
        return False
    return v >= low and (high is None or v <= high)


def _number(v: object) -> bool:
    """A finite JSON number at least 0; never a bool."""
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) and v >= 0


def _str(v: object, low: int, high: int) -> bool:
    return isinstance(v, str) and low <= len(v) <= high


def _match(v: object, regex: re.Pattern[str]) -> bool:
    return isinstance(v, str) and regex.fullmatch(v) is not None


def _sha(v: object) -> bool:
    return _match(v, idgrammar.SHA256_RE)


def _ts(v: object) -> bool:
    return isinstance(v, str) and len(v) <= 40 and _TS.fullmatch(v) is not None


def _opt(v: object, ok: Callable[[object], bool]) -> bool:
    return v is None or ok(v)


def _target_ok(t: object) -> bool:
    return (
        isinstance(t, dict)
        and set(t) == {"path", "tier", "sha256", "size"}
        and _match(t["path"], _PATH)
        and t["tier"] in proposals.TIERS
        and _opt(t["sha256"], _sha)
        and _opt(t["size"], lambda v: _int(v, 0, _MAX_SIZE))
    )


def _refusal_ok(r: object) -> bool:
    return (
        isinstance(r, dict)
        and set(r) == {"rule", "plugin", "version", "source"}
        and _match(r["rule"], _RULE)
        and _opt(r["plugin"], lambda v: _str(v, 1, 128))
        and _opt(r["version"], lambda v: _str(v, 1, 128))
        and _opt(r["source"], lambda v: _str(v, 1, 512))
    )


def _revision_error_ok(e: object) -> bool:
    return (
        isinstance(e, dict)
        and set(e) == {"reason", "run", "at"}
        and e["reason"] in errors.STORED_FAILED_REASONS
        and _int(e["run"], 2, 1000)
        and _ts(e["at"])
    )


def _pair_ok(r: object) -> bool:
    return (
        isinstance(r, dict)
        and set(r) == {"old", "new"}
        and _str(r["old"], 1, 65536)
        and _str(r["new"], 0, 65536)
    )


def _candidate_ok(c: object) -> bool:
    try:
        proposals.check_candidate(c)
    except (ValueError, TypeError):
        return False
    return True


_KEYS = frozenset({
    "id", "state", "reason", "retro_id", "retro_key", "candidate_id", "candidate", "target",
    "refusal", "source", "revision", "runs", "context_paths", "last_revision_error", "outcome",
    "rationale", "replacements", "changed_lines", "changed_ratio", "plan_sha256", "post_sha256",
    "labels", "csession_id", "cost_usd", "num_turns", "warnings", "created_at", "updated_at",
    "drafted_at", "applied_at", "undone_at", "finished_at",
})  # fmt: skip
_OPEN_STATES_WITH_ERROR = ("ready", "no_change")
_FINISHED = ("refused", "rejected", "undone", "failed", "stale")
_NO_REASON = ("drafting", "no_change", "unresolved", "stale", "applied", "undone")


def _fields_ok(o: dict[str, Any]) -> bool:
    """Every field of ``schemas/defs.json#/$defs/proposal`` on its own, without the state rules."""
    labels, warnings, pairs = o["labels"], o["warnings"], o["replacements"]
    return (
        _match(o["id"], idgrammar.PROPOSAL_ID_RE)
        and o["state"] in idgrammar.STATES
        and (o["reason"] is None or o["reason"] in _ALL_REASONS)
        and _match(o["retro_id"], idgrammar.RETRO_ID_RE)
        and _sha(o["retro_key"])
        and _match(o["candidate_id"], idgrammar.CANDIDATE_RE)
        and _candidate_ok(o["candidate"])
        and _opt(o["target"], _target_ok)
        and _opt(o["refusal"], _refusal_ok)
        and (o["source"] is None or o["source"] in proposals.SOURCES)
        and _int(o["revision"], 0, 1000)
        and _int(o["runs"], 0, 1000)
        and isinstance(o["context_paths"], list)
        and len(o["context_paths"]) <= 4
        and all(_match(c, _PATH) for c in o["context_paths"])
        and _opt(o["last_revision_error"], _revision_error_ok)
        and (o["outcome"] is None or o["outcome"] in proposals.OUTCOMES)
        and _opt(o["rationale"], lambda v: _str(v, 1, 1000))
        and isinstance(pairs, list)
        and len(pairs) <= 100
        and all(_pair_ok(r) for r in pairs)
        and _opt(o["changed_lines"], lambda v: _int(v, 0))
        and _opt(o["changed_ratio"], _number)
        and _opt(o["plan_sha256"], _sha)
        and _opt(o["post_sha256"], _sha)
        and isinstance(labels, list)
        and len(labels) <= 64
        and all(_match(x, idgrammar.LABEL_RE) for x in labels)
        and len(set(labels)) == len(labels)
        and _opt(o["csession_id"], lambda v: _match(v, _CSESSION))
        and _opt(o["cost_usd"], _number)
        and _opt(o["num_turns"], lambda v: _int(v, 0))
        and isinstance(warnings, list)
        and len(warnings) <= 16
        and all(w in _OUTPUT_WARNINGS for w in warnings)
        and len(set(warnings)) == len(warnings)
        and _ts(o["created_at"])
        and _ts(o["updated_at"])
        and all(_opt(o[k], _ts) for k in ("drafted_at", "applied_at", "undone_at", "finished_at"))
    )


def _state_rules_ok(o: dict[str, Any]) -> bool:
    """The ``allOf`` cross-field rules of the proposal definition, one block per rule."""
    state, target, reason = o["state"], o["target"], o["reason"]
    if state == "unresolved" and not (
        target is None
        and o["source"] is None
        and o["revision"] == 0
        and o["outcome"] is None
        and not o["replacements"]
        and o["csession_id"] is None
        and o["runs"] == 0
    ):
        return False
    if state not in _OPEN_STATES_WITH_ERROR and o["last_revision_error"] is not None:
        return False
    if state == "ready":
        if not (
            o["outcome"] == "edit"
            and reason is None
            and len(o["replacements"]) >= 1
            and target is not None
            and _sha(o["plan_sha256"])
        ):
            return False
    elif o["plan_sha256"] is not None:
        return False
    if state in ("ready", "applied", "undone") and not (
        isinstance(target, dict)
        and _sha(target["sha256"])
        and _int(target["size"], 0, _MAX_SIZE)
        and _sha(o["post_sha256"])
    ):
        return False
    if (state == "refused") != (o["refusal"] is not None):
        return False
    if (state in _FINISHED) != (o["finished_at"] is not None):
        return False
    if state == "no_change" and not (
        o["outcome"] == "no_change" and not o["replacements"] and isinstance(o["rationale"], str)
    ):
        return False
    allowed = {
        "failed": errors.STORED_FAILED_REASONS,
        "refused": proposals.REFUSED_REASONS,
        "rejected": proposals.REJECTED_REASONS,
    }
    if state in allowed and reason not in allowed[state]:
        return False
    if state in _NO_REASON and reason is not None:
        return False
    if state == "applied" and not (
        o["applied_at"] is not None and _sha(o["post_sha256"]) and target is not None
    ):
        return False
    return state != "undone" or (o["undone_at"] is not None and target is not None)


def _check_object(obj: dict[str, Any]) -> None:
    """The built Proposal object held to ``schemas/defs.json#/$defs/proposal``, by hand: every
    field's bounds and the state rules. A stored value outside them is a corrupt store (exit 12),
    never echoed; ``diff`` (``show --diff``) is added after this check."""
    if set(obj) != _KEYS or not _fields_ok(obj) or not _state_rules_ok(obj):
        raise proposals.corrupt()


def build(
    p: proposals.Proposal, cfg: config.Config
) -> tuple[dict[str, Any], render.ReviewInput, DiffInfo | None, str | None]:
    """The Proposal object (without ``diff``), the review input, the diff when it can be shown
    and, when it cannot, the reason (one of ``REASONS``, or ``None`` when there is nothing to show).

    The object's ``warnings`` hold the proposal warnings only; the caller joins the command
    warnings. Raises the corrupt-store error for any stored value the schema would refuse.
    """
    if p.data["tier"] is not None and p.data["target_path"] is None:
        raise proposals.corrupt()  # a tier belongs to a target
    obj = proposals.to_object(p)
    _check_object(obj)
    info, why = pre_image_diff(p, obj["replacements"], cfg)
    names: set[str] = set(info.warnings) if info else set()
    if obj["last_revision_error"] is not None:
        names.add("last_revision_failed")
    # TODO(#18): retro_redacted needs the retro's redacted count, which the snapshot does not keep.
    # TODO(#25): context_truncated and context_skipped need the staging result of the last run.
    if not gateway.exchange_supported():
        names.add("weaker_apply_guarantee")
    warnings = tuple(w for w in render.WARNINGS if w in names)
    if info is not None:
        obj["changed_lines"] = info.diff.changed_lines
        obj["changed_ratio"] = info.diff.changed_ratio
    obj["warnings"] = list(warnings)
    candidate = obj["candidate"]
    target = obj["target"]
    review = render.ReviewInput(
        proposal_id=obj["id"],
        retro_id=obj["retro_id"],
        candidate_id=obj["candidate_id"],
        target_path=None if target is None else target["path"],
        tier=None if target is None else target["tier"],
        risk=candidate["risk"],
        revision=obj["revision"],
        state=obj["state"],
        pre_sha256=p.data["pre_sha256"],
        plan_sha256=obj["plan_sha256"],
        rationale=obj["rationale"],
        candidate_text=candidate["proposal"],
        findings=[(f["id"], f["title"] or "") for f in candidate["findings"]],
        diff=None if info is None else info.diff,
        warnings=warnings,
        max_lines=cfg.get("display.max_lines"),
    )
    return obj, review, info, why


def view(review: render.ReviewInput) -> str:
    """The review view; a value the renderer refuses is a corrupt store, never echoed."""
    try:
        return render.review_view(review)
    except ValueError:
        raise proposals.corrupt() from None


def diff_string(info: DiffInfo, max_lines: int) -> str:
    """The ``--diff`` string, cut after ``max_lines`` lines with a marker like the view's."""
    return render.escaped_diff(info.diff, max_lines)


def merge_warnings(own: list[str], cfg: Mapping[str, Any] | config.Config) -> list[str]:
    extra = list(cfg.warnings) if isinstance(cfg, config.Config) else []
    return [*own, *(w for w in extra if w not in own)]
