"""Strict validation of the drafting artifact and the stored outcome (docs/interface.md,
Artifact validation and Edit rules).

``artifact_step(prepared, staged, collected)`` is the seam ``session.draft_step`` calls after a
``done`` run. It checks, in this order, and stores the first failure's reason (the row is
``failed``; a changed target is ``stale``):

1. a reported, non-implicit artifact (``no_artifact``);
2. the name ``proposal.json`` and the reported size (``artifact_invalid``);
3. the frozen file, opened with ``O_NOFOLLOW`` and read bounded: regular, its size and SHA-256
   equal to the report (``artifact_invalid``); nothing is parsed before this;
4. strict JSON and the closed schema (``artifact_invalid``);
5. the identity echoes ``proposal_id``, ``run_token`` and ``target_sha256`` (``identity_mismatch``);
6. the marker (``marker_mismatch``);
7. the edit rules of ``edit.apply_pairs`` on the staged bytes with the command's parse budget
   (``invalid_edit`` with ``details.rule``);
8. the target is re-read through a no-follow descriptor and must still have the staged hash
   (else ``stale``).

The model's text is data: nothing from the artifact is ever put in argv, an environment, a
message or a log line, and no path is read from it (the schema has no path key). Any unexpected
exception while reading or validating becomes ``artifact_invalid`` (never exit 1); a signal
(``BaseException``) fails the row ``interrupted`` while the lease is held and is re-raised. On
success the artifact's content (``outcome``, ``rationale``,
``replacements``) is stored in the proposal row and the session's frozen copy is not relied on
afterwards. ``changed_lines``, ``changed_ratio`` and the warnings are not columns: ``show``
derives them again from the stored pairs against the live target.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import (
    config,
    csdocs,
    draft,
    edit,
    gateway,
    idgrammar,
    parse,
    plan,
    proposals,
    resolve,
    staging,
    targets,
)
from .errors import CliError

if TYPE_CHECKING:
    from .prepare import Prepared
    from .session import Collected

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,128}", re.ASCII)
ARTIFACT_NAME = "proposal.json"
MAX_ARTIFACT_BYTES = 65_536
READ_CAP = MAX_ARTIFACT_BYTES + 1
"""The frozen file is read up to this many bytes: one more than allowed, so an oversize file is
seen as oversize and never parsed."""
MAX_JSON_DEPTH = 8
MAX_SCHEMA_PAIRS = 100
"""``schemas/slot/artifact.json`` ``maxItems``; ``limits.max_pairs`` is the edit rule."""
MAX_RATIONALE = 1000
MAX_MARKER = 256
KEYS = frozenset(
    {"proposal_id", "run_token", "target_sha256", "marker", "outcome", "rationale", "replacements"}
)
BUNDLED_SKILL_DIR = ("skills", "improve", "references", "marker.txt")
MARKER_MAX_BYTES = 4096
REVISION = 1
"""A first draft is revision 1."""


class Failure(Exception):
    """A validation step failed. ``reason`` is the stored ``failed`` reason, or ``stale`` (the row
    becomes ``stale``); ``rule`` is the ``invalid_edit`` rule. Never holds artifact text."""

    def __init__(self, reason: str, rule: str | None = None) -> None:
        super().__init__(reason if rule is None else f"{reason}: {rule}")
        self.reason = reason
        self.rule = rule


def _invalid() -> Failure:
    return Failure("artifact_invalid")


# --- steps 2 and 3: the frozen file -----------------------------------------------------------


def read_frozen(frozen: csdocs.Artifact) -> bytes:
    """Steps 2 and 3. Returns the bytes of a regular file whose size and hash are the reported
    ones; raises ``Failure("artifact_invalid")`` otherwise (a link, a missing or oversize file).

    Only the last component of the path is opened no-follow: the path comes from claude-session's
    ``status``, not from the model, so its directories are not checked; the size and hash equal to
    the report are the backstop."""
    if frozen.name != ARTIFACT_NAME or not 0 <= frozen.size <= MAX_ARTIFACT_BYTES:
        raise _invalid()
    try:
        read = gateway.read_nofollow(frozen.path, READ_CAP)
    except OSError:  # a missing file, a link as the last component, no permission
        raise _invalid() from None
    if not read.regular or read.truncated or len(read.data) != frozen.size:
        raise _invalid()
    if not hmac.compare_digest(hashlib.sha256(read.data).hexdigest(), frozen.sha256):
        raise _invalid()
    return read.data


# --- step 4: strict JSON and the closed schema ------------------------------------------------


@dataclass(frozen=True)
class Document:
    """The parsed artifact (every field checked against the closed schema)."""

    proposal_id: str
    run_token: str
    target_sha256: str
    marker: str
    outcome: str
    rationale: str
    pairs: tuple[tuple[str, str], ...]


def _text_ok(value: object, low: int, high: int) -> str:
    """A string of ``low`` to ``high`` characters that encodes as UTF-8 (no lone surrogate)."""
    if not isinstance(value, str) or not low <= len(value) <= high:
        raise _invalid()
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid() from None
    return value


def _pair(item: object) -> tuple[str, str]:
    # ``old`` is not checked for emptiness here: an empty ``old`` is the edit rule ``old_not_found``
    if not isinstance(item, dict) or set(item) != {"old", "new"}:
        raise _invalid()
    old = _text_ok(item["old"], 0, MAX_ARTIFACT_BYTES)
    new = _text_ok(item["new"], 0, MAX_ARTIFACT_BYTES)
    return old, new


def parse_document(raw: bytes) -> Document:
    """Step 4: UTF-8, strict JSON (no duplicate key, no ``NaN`` or infinity, depth at most 8),
    then the closed schema by hand (the tool has no runtime schema library)."""
    try:
        text = raw.decode("utf-8")
        loaded = parse.load_strict_json(text, max_depth=MAX_JSON_DEPTH)
    except (UnicodeDecodeError, parse.ParseError):
        raise _invalid() from None
    if not isinstance(loaded, dict) or set(loaded) != KEYS:
        raise _invalid()
    proposal_id = _text_ok(loaded["proposal_id"], 1, 64)
    run_token = _text_ok(loaded["run_token"], 1, 128)
    target_sha = _text_ok(loaded["target_sha256"], 1, 64)
    if (
        idgrammar.PROPOSAL_ID_RE.fullmatch(proposal_id) is None
        or _TOKEN_RE.fullmatch(run_token) is None
        or idgrammar.SHA256_RE.fullmatch(target_sha) is None
    ):
        raise _invalid()
    marker = _text_ok(loaded["marker"], 1, MAX_MARKER)
    outcome = loaded["outcome"]
    if outcome not in proposals.OUTCOMES:
        raise _invalid()
    rationale = _text_ok(loaded["rationale"], 1, MAX_RATIONALE)
    items = loaded["replacements"]
    if not isinstance(items, list) or len(items) > MAX_SCHEMA_PAIRS:
        raise _invalid()
    pairs = tuple(_pair(item) for item in items)
    if (outcome == "edit") == (len(pairs) == 0):  # edit needs a pair, no_change takes none
        raise _invalid()
    return Document(proposal_id, run_token, target_sha, marker, str(outcome), rationale, pairs)


# --- steps 5 and 6: identity and marker -------------------------------------------------------


def check_identity(doc: Document, staged: staging.Staged) -> None:
    """Step 5. The echoes must be this run's: an artifact of an earlier run has the old token."""
    same = (
        hmac.compare_digest(doc.proposal_id.encode(), staged.proposal_id.encode())
        and hmac.compare_digest(doc.run_token.encode(), staged.run_token.encode())
        and hmac.compare_digest(doc.target_sha256.encode(), staged.target.sha256.encode())
    )
    if not same:
        raise Failure("identity_mismatch")


def expected_marker(cfg: config.Config, skill: str) -> str:
    """The marker the skill must echo: ``draft.skill_marker`` for a configured skill, else the
    one line of the bundled skill's ``references/marker.txt`` (one trailing LF stripped)."""
    if skill != config.DEFAULT_SKILL:
        configured = cfg.get("draft.skill_marker")
        if not isinstance(configured, str) or not configured:
            raise _invalid()
        return configured
    read = gateway.read_nofollow_below(
        draft.bundled_plugin_dir(), BUNDLED_SKILL_DIR, MARKER_MAX_BYTES
    )
    if not read.regular or read.truncated:
        raise _invalid()
    text = read.data.decode("utf-8")
    return text[:-1] if text.endswith("\n") else text


def check_marker(doc: Document, expected: str) -> None:
    if not hmac.compare_digest(doc.marker.encode(), expected.encode()):
        raise Failure("marker_mismatch")


# --- step 7: the edit rules -------------------------------------------------------------------


def edit_limits(cfg: config.Config) -> edit.EditLimits:
    return edit.EditLimits(
        max_pairs=cfg.get("limits.max_pairs"),
        new_text_max_bytes=cfg.get("limits.new_text_max_bytes"),
        target_max_bytes=cfg.get("limits.target_max_bytes"),
        max_changed_ratio=cfg.get("limits.max_changed_ratio"),
        max_diff_lines=cfg.get("display.max_lines"),
    )


def apply_edit(prepared: Prepared, doc: Document) -> edit.EditResult:
    """The edit rules on the bytes the target check read (staged, never re-read here)."""
    cfg = prepared.cfg
    try:
        return edit.apply_pairs(
            prepared.resolved.opened.data,
            doc.pairs,
            name=prepared.resolved.path.rsplit("/", 1)[-1],
            limits=edit_limits(cfg),
            env=dict(os.environ),
            mask_env=cfg.get("redaction.mask_env"),
            home=gateway.home_dir(),
            mode="draft",
            budget=prepared.budget,
        )
    except edit.InvalidEdit as exc:
        raise Failure("invalid_edit", exc.rule) from None


# --- step 8: the target is still the staged one ------------------------------------------------


def target_unchanged(prepared: Prepared, staged: staging.Staged) -> bool:
    """Re-read the target through the no-follow walk of the safe open and compare the hash. A
    target that is gone, no longer a regular file, a link, unreadable (or a context that cannot be
    built) counts as changed.
    The content checks are skipped (``structural``): only the bytes matter here."""
    try:
        ctx = resolve.build_context(prepared.cfg)
        opened = targets.safe_open(
            prepared.resolved.path,
            max_bytes=ctx.max_bytes,
            roots=ctx.roots,
            structural=True,
        )
    except (CliError, OSError, targets.PathError):
        return False
    return hmac.compare_digest(opened.identity.sha256, staged.target.sha256)


# --- the result -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Validated:
    """A proposal that passed every step: the columns to store."""

    event: str
    fields: Mapping[str, Any]


def validate(prepared: Prepared, staged: staging.Staged, collected: Collected) -> Validated:
    """Steps 1 to 8. Raises ``Failure``; any other exception is ``artifact_invalid`` (caller)."""
    frozen = collected.artifact
    if collected.implicit or frozen is None:
        raise Failure("no_artifact")
    doc = parse_document(read_frozen(frozen))
    check_identity(doc, staged)
    check_marker(doc, expected_marker(prepared.cfg, prepared.launch.skill))
    pre = prepared.resolved.opened
    fields: dict[str, Any] = {
        "revision": REVISION,
        "outcome": doc.outcome,
        "rationale": doc.rationale,
        "pre_sha256": staged.target.sha256,
        "target_sha256": staged.target.sha256,
        "target_size": len(pre.data),
    }
    if collected.cost_usd is not None:
        fields["cost_usd"] = collected.cost_usd
    if collected.num_turns is not None:
        fields["num_turns"] = collected.num_turns
    if doc.outcome == "edit":
        result = apply_edit(prepared, doc)
        fields["replacements"] = [{"old": old, "new": new} for old, new in doc.pairs]
        fields["post_sha256"] = result.post_sha256
        fields["plan_sha256"] = plan.Plan(
            action="accept",
            proposal_id=prepared.row.id,
            revision=REVISION,
            path=prepared.resolved.path,
            tier=prepared.resolved.tier,
            pre_sha256=staged.target.sha256,
            size=len(pre.data),
            edit_sha256=plan.edit_sha256(doc.pairs),
            post_sha256=result.post_sha256,
        ).sha256()
        event = "draft_ready"
    else:
        fields["replacements"] = []
        event = "draft_no_change"
    if not target_unchanged(prepared, staged):
        raise Failure("stale")
    return Validated(event, fields)


def _error(failure: Failure) -> CliError:
    if failure.reason == "stale":
        return CliError("refused.stale")
    if failure.reason == "invalid_edit":
        return CliError("failed.invalid_edit", rule=failure.rule)
    return CliError(f"failed.{failure.reason}")


def artifact_step(prepared: Prepared, staged: staging.Staged, collected: Collected) -> None:
    """Validate the artifact and write the row's final state (``ready``, ``no_change``, ``failed``
    or ``stale``), then raise the failure's ``CliError`` for a failure. The lease is released by
    ``session.draft_step``."""
    try:
        try:
            done = validate(prepared, staged, collected)
        except Failure as failure:
            found = failure
        except Exception:  # noqa: BLE001  (never exit 1: an unreadable artifact is an invalid one)
            found = _invalid()
        else:
            with prepared.db.write() as tx:
                proposals.transition(
                    tx, prepared.row.id, done.event, lease=prepared.lease, fields=done.fields
                )
            return
        costs: dict[str, Any] = {}
        if collected.cost_usd is not None:
            costs["cost_usd"] = collected.cost_usd
        if collected.num_turns is not None:
            costs["num_turns"] = collected.num_turns
        with prepared.db.write() as tx:
            if found.reason == "stale":
                proposals.transition(
                    tx, prepared.row.id, "draft_stale", lease=prepared.lease, fields=costs
                )
            else:
                proposals.transition(
                    tx, prepared.row.id, "draft_failed", lease=prepared.lease,
                    reason=found.reason, fields=costs,
                )  # fmt: skip
    except BaseException as signal:
        if not isinstance(signal, Exception):  # a signal or an interrupt: fail the row, re-raise
            _fail_interrupted(prepared)
        raise
    raise _error(found)


def _fail_interrupted(prepared: Prepared) -> None:
    """The lease is still held: ``drafting`` becomes ``failed (interrupted)`` (a row that already
    left ``drafting`` or a lost lease is left as it is). Never raises."""
    with contextlib.suppress(Exception):
        with prepared.db.write() as tx:
            proposals.transition(
                tx, prepared.row.id, "draft_failed", lease=prepared.lease, reason="interrupted"
            )


__all__ = [
    "Document",
    "Failure",
    "Validated",
    "apply_edit",
    "artifact_step",
    "check_identity",
    "check_marker",
    "edit_limits",
    "expected_marker",
    "parse_document",
    "read_frozen",
    "target_unchanged",
    "validate",
]
