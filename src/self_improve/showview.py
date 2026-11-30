"""``show``: the Proposal object and the review view of one stored proposal.

Read-only. The stored row gives everything except the diff, which needs the pre-image: the live
target is read through the safe open and used only when its hash is the stored ``pre_sha256`` (a
changed, missing or refused target shows no diff; the caller says so on standard error). The
pairs are re-applied by ``edit.apply_pairs`` in ``accept`` mode (integrity rules only), so a
tampered pair set shows no diff either.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import config, draft, edit, gateway, hunks, idgrammar, parse, proposals, render, targets
from .errors import CliError

_PATH = re.compile(r"/[^\x00]{0,4095}")
_CSESSION = re.compile(r"cs-[a-z2-7]{8}")


@dataclass(frozen=True)
class DiffInfo:
    diff: hunks.Diff
    warnings: tuple[str, ...]


def _runtime_roots(cfg: config.Config) -> list[str]:
    return [draft.bundled_plugin_dir(), *cfg.get("draft.plugin_dirs")]


def pre_image_diff(
    p: proposals.Proposal, replacements: list[Any], cfg: config.Config
) -> DiffInfo | None:
    """The diff of the stored pairs against the live target, or ``None`` when it cannot be shown
    (no pairs, no recorded pre-image, a refused tier, a target that is not the pre-image)."""
    d = p.data
    if not replacements or d["pre_sha256"] is None or d["target_path"] is None:
        return None
    if d["tier"] not in ("ordinary", "sensitive"):
        return None
    limits = edit.EditLimits(
        max_pairs=cfg.get("limits.max_pairs"),
        new_text_max_bytes=cfg.get("limits.new_text_max_bytes"),
        target_max_bytes=cfg.get("limits.target_max_bytes"),
        max_changed_ratio=cfg.get("limits.max_changed_ratio"),
        max_diff_lines=cfg.get("display.max_lines"),
    )
    home = gateway.home_dir()
    try:
        roots = targets.identity_roots(
            home=home,
            runtime_refused=_runtime_roots(cfg),
            xdg_state_home=os.environ.get("XDG_STATE_HOME"),
            refuse=cfg.get("refuse_paths"),
            sensitive=cfg.get("sensitive_paths"),
        )
        opened = targets.safe_open(
            str(d["target_path"]), max_bytes=limits.target_max_bytes, roots=roots
        )
        if opened.identity.sha256 != d["pre_sha256"]:
            return None
        result = edit.apply_pairs(
            opened.data,
            [(r["old"], r["new"]) for r in replacements],
            name=str(d["target_path"]).rsplit("/", 1)[-1],
            limits=limits,
            env={},
            mask_env=cfg.get("redaction.mask_env"),
            home=home,
            mode="accept",
            expected_post_sha256=d["post_sha256"],
            budget=parse.ParseBudget(),
        )
    except (CliError, targets.PathError, edit.InvalidEdit, edit.TargetRefused, ValueError):
        return None
    names = list(result.warnings)
    if result.trust_key_changed:
        names.append("trust_key_changed")
    return DiffInfo(result.diff, tuple(names))


def _check_object(obj: dict[str, Any]) -> None:
    """The fields ``to_object`` copies unchecked, held to the bounds of ``schemas/defs.json``."""
    rationale = obj["rationale"]
    pairs = obj["replacements"]
    ok = (
        idgrammar.RETRO_ID_RE.fullmatch(str(obj["retro_id"])) is not None
        and idgrammar.CANDIDATE_RE.fullmatch(str(obj["candidate_id"])) is not None
        and idgrammar.SHA256_RE.fullmatch(str(obj["retro_key"])) is not None
        and (rationale is None or (isinstance(rationale, str) and 1 <= len(rationale) <= 1000))
        and isinstance(pairs, list)
        and len(pairs) <= 100
        and all(
            isinstance(r, dict)
            and set(r) == {"old", "new"}
            and isinstance(r["old"], str)
            and isinstance(r["new"], str)
            and 1 <= len(r["old"]) <= 65536
            and len(r["new"]) <= 65536
            for r in pairs
        )
        and isinstance(obj["context_paths"], list)
        and len(obj["context_paths"]) <= 4
        and all(isinstance(c, str) and _PATH.fullmatch(c) for c in obj["context_paths"])
        and isinstance(obj["labels"], list)
        and len(obj["labels"]) <= 64
        and all(isinstance(x, str) and idgrammar.LABEL_RE.fullmatch(x) for x in obj["labels"])
        and all(
            isinstance(obj[k], int) and not isinstance(obj[k], bool) and 0 <= obj[k] <= 1000
            for k in ("revision", "runs")
        )
        and (obj["csession_id"] is None or _CSESSION.fullmatch(str(obj["csession_id"])))
    )
    if not ok:
        raise proposals.corrupt()


def build(
    p: proposals.Proposal, cfg: config.Config
) -> tuple[dict[str, Any], render.ReviewInput, DiffInfo | None]:
    """The Proposal object (without ``diff``), the review input and the diff when it can be shown.

    The object's ``warnings`` hold the proposal warnings only; the caller joins the command
    warnings. Raises the corrupt-store error for any stored value the schema would refuse.
    """
    obj = proposals.to_object(p)
    _check_object(obj)
    info = pre_image_diff(p, obj["replacements"], cfg)
    names: set[str] = set(info.warnings) if info else set()
    if obj["last_revision_error"] is not None:
        names.add("last_revision_failed")
    # TODO(#18): retro_redacted needs the retro's redacted count, which the snapshot does not keep.
    # TODO(#25): context_truncated and context_skipped need the staging result of the last run.
    # TODO(#34): weaker_apply_guarantee comes from the apply sequence's outcome.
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
    return obj, review, info


def view(review: render.ReviewInput) -> str:
    """The review view; a value the renderer refuses is a corrupt store, never echoed."""
    try:
        return render.review_view(review)
    except ValueError:
        raise proposals.corrupt() from None


def diff_string(info: DiffInfo) -> str:
    return render.escaped_diff(info.diff)


def merge_warnings(own: list[str], cfg: Mapping[str, Any] | config.Config) -> list[str]:
    extra = list(cfg.warnings) if isinstance(cfg, config.Config) else []
    return [*own, *(w for w in extra if w not in own)]
