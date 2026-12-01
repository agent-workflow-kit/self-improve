"""``accept`` and ``undo`` up to a confirmed plan (docs/interface.md, Accept order steps 1 to 12).

This module runs the checks, builds the plan, shows it, asks for the confirmation and takes the
proposal's lease and the target's lock; then it hands a ``ConfirmedPlan`` to the executor the
command passes in. The write sequence, the pre-image copy, the audit records and the recovery
belong to that executor (``apply.execute`` for both ``accept`` and ``undo``).

Everything is derived again from the stored proposal and the live file (never from the stored
plan hash, tier or any text a model wrote), and every check fails closed:

* the target is opened by the safe open and then opened once more with the identity of the first
  open (``resolve.recheck``), so the bytes used come from the verified file;
* ``show``'s relaxed ``showview.pre_image_diff`` is not used: a failure here is an exit, never
  "no diff";
* the plan hash covers the target (path, tier, pre-image hash, size), the edit and the result;
  ``Derived.review_sha256`` additionally binds what the reviewer saw (the warnings included).
"""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import (
    audit,
    config,
    confirm,
    edit,
    gateway,
    hooks,
    hunks,
    leases,
    parse,
    plan,
    proposals,
    render,
    resolve,
    retention,
    secrets,
    sessioncleanup,
    showview,
    sigexit,
    statedir,
    store,
    targets,
)
from . import (
    recovery as recovery_mod,
)
from .commands.base import Invocation
from .errors import CliError
from .proposals import Proposal

BACKUP_READ_CAP = 16 * 1024 * 1024
"""The most a pre-image copy is read for (the copy was a target of at most ``target_max_bytes``,
and the limit may have been lowered since): a longer file is not the copy."""
_GONE_RULES = ("missing", "not_regular")
"""The rules of a file that is gone or no longer a regular file (``targets.reopen`` as well)."""


class StepFailure(Exception):
    """A check of steps 4 to 6 failed: ``error`` is the exit, ``event`` the state write (accept
    only; ``None`` leaves the proposal unchanged)."""

    def __init__(
        self,
        error: CliError,
        event: str | None = None,
        reason: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(error.message)
        self.error = error
        self.event = event
        self.reason = reason
        self.fields = fields or {}


@dataclass(frozen=True)
class Derived:
    """What steps 4 to 7 produced: the plan, the bytes it replaces and writes, and the view."""

    action: str
    proposal: Proposal
    plan: plan.Plan
    plan_sha256: str
    identity: targets.FileIdentity
    """The target as opened at step 4 (device, inode, mode, owner, size, hash; mtime excluded):
    the write sequence opens the file again and requires this identity."""
    pre: bytes
    """The bytes the write replaces, as read through the verified descriptor."""
    post: bytes
    """The bytes the write puts in place (for ``undo``: the stored pre-image copy)."""
    tier: str
    warnings: tuple[str, ...]
    summary: dict[str, Any]
    review: str
    summary_line: str
    review_sha256: str
    parent: str
    source: str
    target_class: str | None

    @property
    def sensitive(self) -> bool:
        return self.tier == "sensitive"

    def document(self, cfg: config.Config) -> dict[str, Any]:
        """The ``accept`` / ``undo`` ``--dry-run --json`` document (no model, retro or file
        text: schemas/cli/plan.json)."""
        return {
            "plan": self.plan.document(),
            "plan_sha256": self.plan_sha256,
            "tier": self.tier,
            "needs_allow_sensitive": self.sensitive,
            "yes_allowed": not self.sensitive,
            "warnings": showview.merge_warnings(list(self.warnings), cfg),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ConfirmedPlan:
    """The hand-off to the write sequence (``apply.execute`` for ``accept`` and ``undo``).

    The human (or ``--yes --expect-plan``) confirmed exactly ``derived.plan_sha256``; step 12
    re-ran steps 4 to 6 under the held lease and found the same plan and the same review. The
    executor still re-verifies the file itself (Accept order, write sequence) and must reopen it
    with ``derived.identity`` (``targets.reopen``). ``lease`` and the target lock are held until
    the executor returns; it renews the lease (``leases.renew``) while it works, writes the
    ``applies`` row, the audit records and the state change as the holder, and fires the
    ``pre-accept`` hook (step 13) before the audit record.
    """

    derived: Derived
    confirmed_by: str
    """``yes`` (``--yes --expect-plan``) or ``tty`` (typed on the terminal)."""
    allow_sensitive: bool
    db: store.Store
    state: statedir.StateDir
    lease: leases.Lease
    cfg: config.Config
    actor: str
    actor_source: str
    decision_ids: tuple[str, ...]
    stdin_tty: bool
    after_release: list[Callable[[bool], None]] = field(default_factory=list)
    """Steps the executor defers until the lease and the target lock are released (Accept order
    step 15: the draft session is forgotten, then ``post-accept`` fires). ``run`` calls them in
    order once the ``ExitStack`` is closed, whatever the executor returned or raised."""


Executor = Callable[[ConfirmedPlan, Invocation], int]


# --- loading and the step 2/3 checks ---------------------------------------------------------


def _load(conn: sqlite3.Connection, ref: str) -> Proposal:
    found = proposals.get(conn, proposals.resolve_ref(conn, ref))
    if found is None:
        raise CliError("not_found")
    return found


def check_free(
    inv: Invocation, conn: sqlite3.Connection, p: Proposal, now: datetime | None = None
) -> None:
    """Steps 2 and 3 of ``accept``, ``undo`` and ``reject --dry-run``: an ``applies`` row or a
    live lease is ``already_running``.

    A dry run that finds an ``applies`` row (a crashed apply) says ``recovery_pending`` on standard
    error before it exits (docs/interface.md, Apply recovery): the error envelope has no warnings
    slot and ``--quiet`` does not silence it.
    """
    # Recovery has run before this (``run``, never under --dry-run).
    busy = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)", (p.id,)
    ).fetchone()[0]
    if busy and inv.dry_run:
        inv.warn("warning: recovery_pending")
    if busy or leases.is_live_in(conn, p.id, gateway.now() if now is None else now):
        raise CliError("refused.already_running")


def _check_state(action: str, p: Proposal) -> None:
    """Step 3: ``ready`` for accept, ``applied`` for undo; a finished one is exit 10."""
    wanted = "ready" if action == "accept" else "applied"
    if p.state == wanted:
        return
    finished = ("applied", "undone") if action == "accept" else ("undone",)
    if p.state in finished:
        raise CliError("not_found.already_in_state", state=p.state)
    raise CliError("refused.not_ready", state=p.state, expected=[wanted])


# --- the checks of steps 4 to 6 --------------------------------------------------------------


def _stale(action: str) -> StepFailure:
    if action == "accept":
        return StepFailure(CliError("refused.stale"), "accept_stale")
    return StepFailure(CliError("refused.target_changed"))


def _refusal(rule: str) -> dict[str, Any]:
    return {"rule": rule, "plugin": None, "version": None, "source": None}


def _refused(action: str, rule: str) -> StepFailure:
    error = CliError("refused.refused_target", rule=rule)
    if action != "accept":
        return StepFailure(error)
    return StepFailure(
        error,
        "accept_refused",
        "refused_target",
        {"tier": "refused", "refusal": _refusal(rule)},
    )


def _open_failure(action: str, exc: CliError) -> StepFailure | CliError:
    """Map a safe-open or recheck refusal to the proposal's outcome (steps 4 and 5)."""
    reason = exc.details.get("reason")
    if reason == "stale":
        return _stale(action)
    if reason == "refused_target":
        rule = str(exc.details.get("rule", ""))
        if rule in _GONE_RULES:  # accept: stale; undo: target_changed
            return _stale(action)
        return _refused(action, rule)
    # plugin_cache (a stored path can never newly become one: propose refused it first), store
    # errors and the like are the caller's exit; the proposal is left alone.
    return exc


def _open_target(
    ctx: resolve.TargetContext,
    action: str,
    path: str,
    source: str,
    target_class: str | None,
    expected: targets.FileIdentity | None,
) -> resolve.Resolved:
    """Step 4: open the stored path by the safe open, then again with the first open's identity.

    ``expected`` is the identity confirmed at step 4 when step 12 re-runs this; then the first
    open is skipped and any difference is ``stale``.
    """
    entry_source = "config" if source == "config" else "flag"  # ``resolve`` named the path itself
    try:
        if expected is None:
            plugin = targets.plugin_cache_refusal(path)
            if plugin is not None:
                raise plugin
            decision = targets.decide_tier(
                path,
                home=ctx.home,
                executable=False,
                runtime_refused=ctx.runtime_refused,
                xdg_state_home=ctx.xdg_state_home,
                refuse=ctx.refuse,
                sensitive=ctx.sensitive,
                ordinary=ctx.ordinary,
            )
            if decision.tier == "refused":  # a refused path is never opened
                raise CliError("refused.refused_target", rule=decision.rule)
            expected = targets.safe_open(
                path, max_bytes=ctx.max_bytes, roots=ctx.roots, structural=action == "undo"
            ).identity
        return resolve.recheck(
            ctx,
            path,
            expected,
            source=entry_source,
            target_class=target_class if entry_source == "config" else None,
            require_entry=action == "accept",
            structural=action == "undo",
        )
    except CliError as exc:
        mapped = _open_failure(action, exc)
        if isinstance(mapped, StepFailure):
            raise mapped from None
        raise mapped from None


def _screen_target(action: str, opened: targets.OpenedTarget, cfg: config.Config) -> None:
    """The target's own text must not hold a secret (accept only: the bytes an undo restores
    were screened when they were the pre-image)."""
    if action != "accept":
        return
    if opened.target is None:
        raise ValueError("accept opens the target with its content checks")
    try:
        hit = secrets.screen(
            opened.target.text,
            env=dict(os.environ),
            mask_env=cfg.get("redaction.mask_env"),
            home=gateway.home_dir(),
        )
    except ValueError:
        raise _refused(action, "target_too_large") from None
    if hit is not None:
        raise _refused(action, secrets.RULE)


def _make_plan(**fields: Any) -> plan.Plan:
    """``plan.Plan`` over stored values: a value out of range is a corrupt store (exit 12)."""
    try:
        return plan.Plan(**fields)
    except ValueError:
        raise proposals.corrupt() from None


def _limits(cfg: config.Config) -> edit.EditLimits:
    return edit.EditLimits(
        max_pairs=cfg.get("limits.max_pairs"),
        new_text_max_bytes=cfg.get("limits.new_text_max_bytes"),
        target_max_bytes=cfg.get("limits.target_max_bytes"),
        max_changed_ratio=cfg.get("limits.max_changed_ratio"),
        max_diff_lines=cfg.get("display.max_lines"),
    )


def _pairs(obj: dict[str, Any]) -> list[tuple[str, str]]:
    raw = obj["replacements"]
    if not isinstance(raw, list) or not raw:
        raise proposals.corrupt()
    out: list[tuple[str, str]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or set(item) != {"old", "new"}
            or not isinstance(item["old"], str)
            or not isinstance(item["new"], str)
        ):
            raise proposals.corrupt()
        out.append((item["old"], item["new"]))
    return out


def _warning_names(extra: tuple[str, ...], obj: dict[str, Any]) -> tuple[str, ...]:
    names = set(extra)
    if obj["last_revision_error"] is not None:
        names.add("last_revision_failed")
    # TODO(#18): retro_redacted; TODO(#25): context_truncated and context_skipped.
    if not gateway.exchange_supported():
        names.add("weaker_apply_guarantee")
    return tuple(w for w in render.WARNINGS if w in names)


def _apply_accept(
    opened: targets.OpenedTarget,
    pairs: list[tuple[str, str]],
    p: Proposal,
    cfg: config.Config,
    budget: parse.ParseBudget,
) -> edit.EditResult:
    """Step 6 of accept: the pairs again, the integrity rules only, the stored post hash."""
    path = str(p.target_path)
    try:
        result = edit.apply_pairs(
            opened.data,
            pairs,
            name=path.rsplit("/", 1)[-1],
            limits=_limits(cfg),
            env=dict(os.environ),
            mask_env=cfg.get("redaction.mask_env"),
            home=gateway.home_dir(),
            mode="accept",
            expected_post_sha256=p.data["post_sha256"],
            budget=budget,
        )
    except edit.InvalidEdit as exc:
        if exc.rule == "diff_too_long":  # step 7: a reviewer never confirms a cut diff
            raise StepFailure(CliError("refused.too_large")) from None
        raise StepFailure(
            CliError("failed.invalid_edit", rule=exc.rule), "accept_failed", "invalid_edit"
        ) from None
    except edit.TargetRefused as exc:
        raise _refused("accept", exc.rule) from None
    except (ValueError, TypeError):
        raise proposals.corrupt() from None
    if result.post_sha256 == opened.identity.sha256:  # step 6 asserts the inequality
        raise StepFailure(
            CliError("failed.invalid_edit", rule="post_mismatch"), "accept_failed", "invalid_edit"
        )
    return result


def _read_backup(state: statedir.StateDir, proposal_id: str, pre_sha256: str) -> bytes:
    """Undo step 6: the pre-image copy, read once without following a link at any component
    (a symlinked ``backups/<id>`` is ``backup_corrupt``)."""
    try:
        read = gateway.read_nofollow_below(
            str(state.root), ("backups", proposal_id, "pre"), BACKUP_READ_CAP
        )
    except FileNotFoundError:
        raise StepFailure(CliError("refused.backup_expired")) from None
    except OSError as exc:
        if exc.errno == errno.ENOTDIR:
            raise StepFailure(CliError("refused.backup_expired")) from None
        raise StepFailure(CliError("refused.backup_corrupt")) from None
    if not read.regular or read.truncated or hashlib.sha256(read.data).hexdigest() != pre_sha256:
        raise StepFailure(CliError("refused.backup_corrupt"))
    return read.data


def _locate(text: str, old: str) -> int:
    start = text.find(old)
    if start < 0 or text.find(old, start + 1) >= 0 or not old:
        raise proposals.corrupt()
    return start


def _swap_lines(lines: tuple[hunks.HunkLine, ...]) -> tuple[hunks.HunkLine, ...]:
    """Flip ``-`` and ``+``; within each run of changes the removals come first, as in a diff."""
    out: list[hunks.HunkLine] = []
    removed: list[hunks.HunkLine] = []
    added: list[hunks.HunkLine] = []
    for line in lines:
        if line.kind == " ":
            out += [*removed, *added, line]
            removed, added = [], []
        elif line.kind == "-":
            added.append(hunks.HunkLine("+", line.text, line.terminated))
        else:
            removed.append(hunks.HunkLine("-", line.text, line.terminated))
    return tuple([*out, *removed, *added])


def _invert(diff: hunks.Diff, current_text: str) -> hunks.Diff:
    """The diff from the edited text back to the original: every hunk with its sides swapped."""
    flipped = tuple(
        hunks.Hunk(
            old_start=h.new_start,
            old_count=h.new_count,
            new_start=h.old_start,
            new_count=h.old_count,
            lines=_swap_lines(h.lines),
        )
        for h in diff.hunks
    )
    return hunks.Diff(
        flipped,
        len(current_text.splitlines()),
        diff.added,
        diff.removed,
        diff.max_line_bytes,
    )


def _undo_diff(
    pre_text: str, current_text: str, pairs: list[tuple[str, str]], max_lines: int
) -> hunks.Diff:
    """The diff that turns the current text back into ``pre_text``, from the stored pairs.

    The pairs applied to the pre-image must give the current text exactly; anything else means
    the store and the copy disagree, which is a corrupt store (exit 12), never a shown diff.
    The diff is the forward diff with its sides swapped, so a pair that deleted text shows as
    an insertion.
    """
    found = sorted((_locate(pre_text, old), old, new) for old, new in pairs)
    spans: list[edit.Span] = []
    pieces: list[str] = []
    cursor = 0
    for start, old, new in found:
        if start < cursor:
            raise proposals.corrupt()
        pieces.append(pre_text[cursor:start])
        pieces.append(new)
        spans.append(edit.Span(start, start + len(old), new))
        cursor = start + len(old)
    pieces.append(pre_text[cursor:])
    if "".join(pieces) != current_text:
        raise proposals.corrupt()
    if not hunks.pairs_within_line_bounds(
        [(pre_text[sp.start : sp.end], sp.new) for sp in spans], max_lines
    ):
        raise StepFailure(CliError("refused.too_large"))
    try:
        forward = hunks.diff_spans(pre_text, spans)
    except ValueError:
        raise proposals.corrupt() from None
    return _invert(forward, current_text)


def _check_diff_size(diff: hunks.Diff, max_lines: int) -> None:
    if diff.diff_lines > max_lines or diff.max_line_bytes > hunks.MAX_HUNK_LINE_BYTES:
        raise StepFailure(CliError("refused.too_large"))


def derive(
    action: str,
    p: Proposal,
    cfg: config.Config,
    ctx: resolve.TargetContext,
    state: statedir.StateDir,
    budget: parse.ParseBudget,
    *,
    expected: targets.FileIdentity | None = None,
) -> Derived:
    """Steps 4 to 7: open, read, re-apply, plan and render. Raises ``StepFailure`` (or a
    ``CliError`` that leaves the proposal alone) and never writes."""
    obj = proposals.to_object(p)
    path = p.target_path
    pre_sha, post_sha = p.data["pre_sha256"], p.data["post_sha256"]
    if (
        path is None
        or not isinstance(pre_sha, str)
        or not isinstance(post_sha, str)
        or obj["source"] not in proposals.SOURCES
        or targets.path_error(path) is not None
        or not path.startswith("/")
    ):
        raise proposals.corrupt()
    pairs = _pairs(obj)
    max_lines: int = cfg.get("display.max_lines")
    source: str = obj["source"]
    target_class: str | None = obj["candidate"]["target_class"]

    resolved = _open_target(ctx, action, path, source, target_class, expected)  # step 4
    opened = resolved.opened
    _screen_target(action, opened, cfg)
    current = opened.identity
    if action == "accept":
        if current.sha256 != pre_sha:  # step 5
            raise _stale(action)
        result = _apply_accept(opened, pairs, p, cfg, budget)  # step 6
        pre_bytes, post_bytes, diff = opened.data, result.post, result.diff
        warnings = _warning_names(
            (*result.warnings, *(("trust_key_changed",) if result.trust_key_changed else ())),
            obj,
        )
        new_text_bytes = sum(len(new.encode("utf-8")) for _old, new in pairs)
        the_plan = _make_plan(
            action="accept",
            proposal_id=p.id,
            revision=obj["revision"],
            path=path,
            tier=resolved.tier,
            pre_sha256=current.sha256,
            size=current.size,
            edit_sha256=plan.edit_sha256(pairs),
            post_sha256=result.post_sha256,
        )
    else:
        if current.sha256 != post_sha:  # step 5
            raise _stale(action)
        backup = _read_backup(state, p.id, pre_sha)  # step 6
        pre_bytes, post_bytes = opened.data, backup  # the write replaces the current bytes
        try:
            pre_text = backup.decode("utf-8")
        except UnicodeDecodeError:
            raise StepFailure(CliError("refused.backup_corrupt")) from None
        try:  # the bytes equal the stored post image: decode only now (undo opens structurally)
            current_text = edit.decode_target(opened.data, max_bytes=ctx.max_bytes).text
        except edit.TargetRefused as exc:
            raise _refused(action, exc.rule) from None
        diff = _undo_diff(pre_text, current_text, pairs, max_lines)
        warnings = _warning_names((), obj)
        new_text_bytes = sum(len(old.encode("utf-8")) for old, _new in pairs)
        the_plan = _make_plan(
            action="undo",
            proposal_id=p.id,
            revision=obj["revision"],
            path=path,
            tier=resolved.tier,
            pre_sha256=current.sha256,
            size=current.size,
            edit_sha256=None,
            post_sha256=pre_sha,
        )
    _check_diff_size(diff, max_lines)  # step 7
    plan_sha = the_plan.sha256()
    candidate = obj["candidate"]
    review = _render(
        lambda: render.review_view(
            render.ReviewInput(
                proposal_id=p.id,
                retro_id=obj["retro_id"],
                candidate_id=obj["candidate_id"],
                target_path=path,
                tier=resolved.tier,
                risk=candidate["risk"],
                revision=obj["revision"],
                state=p.state,
                pre_sha256=pre_sha,
                plan_sha256=plan_sha,
                rationale=obj["rationale"],
                candidate_text=candidate["proposal"],
                findings=[(f["id"], f["title"] or "") for f in candidate["findings"]],
                diff=diff,
                warnings=warnings,
                max_lines=max_lines,
            )
        )
    )
    summary_line = _render(
        lambda: render.confirmation_summary(
            resolved.tier, diff.added, diff.removed, warnings, plan_sha
        )
    )
    return Derived(
        action=action,
        proposal=p,
        plan=the_plan,
        plan_sha256=plan_sha,
        identity=current,
        pre=pre_bytes,
        post=post_bytes,
        tier=resolved.tier,
        warnings=warnings,
        summary={
            "proposal_id": p.id,
            "revision": obj["revision"],
            "target_path": path,
            "pairs": len(pairs),
            "added_lines": diff.added,
            "removed_lines": diff.removed,
            "changed_ratio": diff.changed_ratio,
            "diff_lines": diff.diff_lines,
            "new_text_bytes": new_text_bytes,
            "risk": candidate["risk"],
        },
        review=review,
        summary_line=summary_line,
        review_sha256=plan.review_digest(review, summary_line),
        parent=the_plan.parent,
        source=source,
        target_class=target_class,
    )


def _render(make: Callable[[], str]) -> str:
    """A value the renderer refuses is a corrupt store, never echoed."""
    try:
        return make()
    except ValueError:
        raise proposals.corrupt() from None


# --- recording a failed step -----------------------------------------------------------------


def _record(
    db: store.Store, p: Proposal, failure: StepFailure, inv: Invocation, lease: leases.Lease | None
) -> Proposal | None:
    """Write the proposal's outcome of a failed step 4 to 6 (compare-and-set; lease-free before
    the lease is taken, fenced on its token at step 12) and log the state entered."""
    if failure.event is None:
        return None
    with db.write() as tx:
        proposals.transition(
            tx,
            p.id,
            failure.event,
            lease=lease,
            reason=failure.reason,
            fields=failure.fields or None,
        )
        after = proposals.get(tx, p.id)
    if after is not None and not retention.log_entered(after, inv.actor, inv.decision_ids):
        inv.note("warning: the log record could not be written")
    if after is not None:  # a state that keeps no draft session (best effort; prune retries)
        sessioncleanup.forget_after_state_entry(db, after)
    return after


def _name_later(conn: sqlite3.Connection, p: Proposal, error: CliError) -> CliError:
    """``target_changed`` names the latest applied proposal on the same path that was applied after
    ``p`` (``details.proposal_id``), when one exists: undo that one first. Anything else is
    returned as it is."""
    if error.details.get("reason") != "target_changed":
        return error
    applied_at = p.data["applied_at"]
    if p.target_path is None or not isinstance(applied_at, str):
        return error
    own = conn.execute(
        f"SELECT {proposals.well_formed('a')} FROM (SELECT ? AS a)", (applied_at,)
    ).fetchone()[0]
    if not own:
        return error
    found = conn.execute(
        "SELECT id FROM proposals WHERE target_path = ? AND state = 'applied' AND id <> ?"
        f" AND {proposals.well_formed('applied_at')} AND applied_at >= ?"
        " ORDER BY applied_at DESC, id DESC LIMIT 1",
        (p.target_path, p.id, applied_at),
    ).fetchone()
    if found is None or audit.PROPOSAL_ID_RE.match(found[0]) is None:
        return error
    return CliError("refused.target_changed", proposal_id=found[0])


def _fire_attention(cfg: config.Config, after: Proposal) -> None:
    """``post-attention`` for a row that ended ``failed``. A signal while the hook runs is
    dropped here: the stored ``CliError`` is what is reported, not the signal's exit code."""
    try:
        hooks.fire_post_attention(cfg, after, "draft_failed")
    except sigexit.SignalExit:
        pass


def _attempt(
    db: store.Store,
    p: Proposal,
    inv: Invocation,
    lease: leases.Lease | None,
    make: Callable[[], Derived],
    cfg: config.Config,
    deferred: list[Callable[[bool], None]] | None = None,
) -> Derived:
    """Run steps 4 to 7 and write the proposal's outcome when one fails. A proposal that ends
    ``failed`` fires ``post-attention`` (issue #40) once the lease is released: at once when none
    is held, else with the caller's deferred steps."""
    try:
        return make()
    except StepFailure as failure:
        after = _record(db, p, failure, inv, lease)
        if after is not None and after.state == "failed":
            if deferred is None:
                _fire_attention(cfg, after)
            else:
                deferred.append(
                    lambda signalled: None if signalled else _fire_attention(cfg, after)
                )
        with db.read() as conn:
            named = _name_later(conn, p, failure.error)
        raise named from None


# --- the command -----------------------------------------------------------------------------


def run(inv: Invocation, action: str, execute: Executor) -> int:
    """``accept`` or ``undo`` PROPOSAL_ID through the confirmation; ``execute`` writes."""
    args = inv.args
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    yes = bool(getattr(args, "yes", False))
    actor = inv.actor
    if actor is None:
        raise ValueError("accept and undo resolve an actor")
    if yes:  # step 1
        if not actor.value.startswith("human:"):
            raise CliError("refused.actor_not_human")
        if args.allow_sensitive:
            raise CliError("refused.sensitive_not_allowed")
    cfg = config.load(strict=True)
    ctx = resolve.build_context(cfg)
    budget = parse.ParseBudget()  # one per command
    ref: str = args.proposal_id

    if inv.dry_run:
        db = store.open_store(read_only=True)
        if db is None:
            raise CliError("not_found")
        with db, db.read() as conn:
            p = _load(conn, ref)
            check_free(inv, conn, p)
            _check_state(action, p)
            state = statedir.StateDir(db.path.parent)
            try:
                derived = derive(action, p, cfg, ctx, state, budget)
            except StepFailure as failure:  # steps 4 to 6 change no state under --dry-run
                raise _name_later(conn, p, failure.error) from None
        if inv.json:
            inv.emit(derived.document(cfg))
        else:
            inv.say(derived.review + derived.summary_line)
        return 0

    with store.open_store() as db:
        state = statedir.StateDir(db.path.parent)
        recovery = recovery_mod.recover_all(db, state, cfg)  # step 2: before step 3, never dry
        for warning in recovery.warnings:
            inv.note(f"warning: {warning}")
        for note in recovery.notes:
            inv.note(note)
        with db.read() as conn:
            p = _load(conn, ref)
            check_free(inv, conn, p)
            _check_state(action, p)
        derived = _attempt(
            db, p, inv, None, lambda: derive(action, p, cfg, ctx, state, budget), cfg
        )
        return _confirm_and_hand_off(inv, action, execute, db, state, p, cfg, budget, derived)


def _confirm_and_hand_off(
    inv: Invocation,
    action: str,
    execute: Executor,
    db: store.Store,
    state: statedir.StateDir,
    p: Proposal,
    cfg: config.Config,
    budget: parse.ParseBudget,
    derived: Derived,
) -> int:
    args = inv.args
    yes = bool(getattr(args, "yes", False))
    allow_sensitive = bool(args.allow_sensitive)
    if derived.sensitive and not allow_sensitive:  # step 9
        raise CliError("refused.sensitive_not_allowed", plan_sha256=derived.plan_sha256)
    expect: str | None = args.expect_plan
    if expect is not None and expect != derived.plan_sha256:  # step 10
        raise CliError("refused.plan_mismatch", plan_sha256=derived.plan_sha256)
    if yes:  # a sensitive plan with --yes was refused at step 9 (no --allow-sensitive allowed)
        confirmed_by = "yes"
    else:
        confirm.ask(
            derived.review,
            derived.summary_line,
            plan_sha256=derived.plan_sha256,
            sensitive=derived.sensitive,
        )
        confirmed_by = "tty"

    deferred: list[Callable[[bool], None]] = []
    signalled = False
    try:
        return _locked(
            inv, action, execute, db, state, p, cfg, budget, derived, confirmed_by, deferred
        )
    except sigexit.SignalExit:
        signalled = True  # its exit code wins; the post hook is skipped
        raise
    finally:  # the lock and the lease are released here (Accept order step 15)
        for step in deferred:
            step(signalled)


def _locked(
    inv: Invocation,
    action: str,
    execute: Executor,
    db: store.Store,
    state: statedir.StateDir,
    p: Proposal,
    cfg: config.Config,
    budget: parse.ParseBudget,
    derived: Derived,
    confirmed_by: str,
    deferred: list[Callable[[bool], None]],
) -> int:
    allow_sensitive = bool(inv.args.allow_sensitive)
    with ExitStack() as stack:
        lease = leases.acquire(db, p.id)  # step 11: never held while waiting for a person
        try:
            stack.callback(leases.release, db, lease)
        except BaseException:  # an interrupt between the acquire and the registration
            leases.release(db, lease)
            raise
        stack.enter_context(statedir.target_lock(state, derived.plan.path))
        # step 12: the row, then steps 4 to 6 again with the confirmed identity
        with db.read() as conn:
            again = _load(conn, p.id)
            busy = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)", (p.id,)
            ).fetchone()[0]
        wanted = "ready" if derived.action == "accept" else "applied"
        if busy or again.state != wanted or again.data["revision"] != p.data["revision"]:
            raise CliError("refused.not_ready", state=again.state, expected=[wanted])
        cfg = config.load(strict=True)  # the config may have changed during the prompt
        ctx = resolve.build_context(cfg)  # (the same check at step 12 as at step 4)
        second = _attempt(
            db,
            again,
            inv,
            lease,
            lambda: derive(action, again, cfg, ctx, state, budget, expected=derived.identity),
            cfg,
            deferred,
        )
        if (
            second.plan_sha256 != derived.plan_sha256
            or second.review_sha256 != derived.review_sha256
        ):
            raise CliError("refused.plan_mismatch", plan_sha256=second.plan_sha256)
        confirmed = ConfirmedPlan(
            derived=second,
            confirmed_by=confirmed_by,
            allow_sensitive=allow_sensitive,
            db=db,
            state=state,
            lease=lease,
            cfg=cfg,
            actor=(inv.actor.value if inv.actor else ""),
            actor_source=(inv.actor.source if inv.actor else ""),
            decision_ids=tuple(inv.decision_ids),
            stdin_tty=gateway.stdin_is_tty(),
            after_release=deferred,
        )
        return execute(confirmed, inv)
