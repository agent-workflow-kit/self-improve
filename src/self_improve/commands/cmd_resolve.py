"""``resolve``: give an unresolved proposal its target and draft it.

``docs/interface.md`` (resolve, Proposal lifecycle) is normative. Only an ``unresolved`` proposal
may be resolved (else exit 20 ``not_ready``). The keyed lookup runs first, before the target is
read: if a proposal with the key ``(candidate, target)`` exists it is returned and the unresolved
row is superseded (a live one exits 20 ``already_running``). Otherwise the target goes through
the checks of ``propose`` (steps 6 and 7), the explicit context files are opened (a failure exits
20 and leaves the row untouched), and one transaction moves the row to its new key, reserves a
slot and takes the lease; then steps 11 to 14 run as for ``propose`` (``cmd_propose``'s hand-off).

``resolve`` works from the stored candidate snapshot and never reads the retro: it makes no
``session-audit`` call at all.
"""

from __future__ import annotations

import argparse

from .. import (
    config,
    draft,
    idgrammar,
    parse,
    prepare,
    proposals,
    recovery,
    render,
    resolve,
    retention,
    statedir,
    store,
)
from ..errors import CliError, usage
from . import cmd_propose
from .base import STATE_CHANGING, Command, Invocation


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    parser.add_argument(
        "--target", required=True, metavar="PATH", type=idgrammar.path_arg("--target")
    )
    parser.add_argument(
        "--context-file",
        action="append",
        default=[],
        metavar="PATH",
        type=idgrammar.path_arg("--context-file"),
    )


def check(args: argparse.Namespace) -> None:
    if len(args.context_file) > prepare.MAX_CONTEXT_FILES:
        raise usage("--context-file", "At most 4 --context-file flags.")


# --- target checks (steps 6 and 7) ------------------------------------------------------------


def _checked(
    tctx: resolve.TargetContext,
    screen: prepare.Screen,
    explicit: cmd_propose._Explicit,
    path: str,
    context_paths: tuple[str, ...],
) -> tuple[
    proposals.TargetInfo,
    resolve.Resolved | None,
    CliError | None,
    tuple[prepare.ContextFile, ...],
    tuple[str, ...],
]:
    """``(info, opened, refusal, context, warnings)``: the checked target of the row to store.

    A refused target gives ``info`` with the refusal and no bytes; an explicit context failure
    raises (exit 20) before anything is stored.
    """
    try:
        opened = prepare.checked_target(tctx, lambda: resolve.resolve_flag(tctx, path), screen)
    except CliError as exc:
        if not prepare.is_refusal(exc):
            raise
        info = proposals.TargetInfo(
            path,
            "refused",
            "resolve",
            context_paths=context_paths,
            refused_reason=str(exc.details["reason"]),
            refusal=prepare.refusal_object(exc),
        )
        return info, None, exc, (), ()
    info = proposals.TargetInfo(
        path,
        opened.tier,  # type: ignore[arg-type]
        "resolve",
        sha256=opened.opened.identity.sha256,
        size=opened.opened.identity.size,
        context_paths=context_paths,
    )
    files = explicit.files()
    auto, warnings = prepare.automatic_context(tctx, screen, opened.path, files)
    return info, opened, None, (*files, *auto), warnings


# --- output -----------------------------------------------------------------------------------


def _emit(inv: Invocation, row: proposals.Proposal, warnings: tuple[str, ...]) -> int:
    obj = proposals.to_object(row)
    obj["warnings"] = list(warnings)
    if inv.json:
        inv.emit(obj)
    else:
        d = row.data
        reason = f" ({d['reason']})" if d["reason"] else ""
        inv.say(render.escape_line(f"{row.id} {d['candidate_id']} {d['state']}{reason}"))
    return 0


def _log_superseded(hand: cmd_propose.Hand, made: proposals.Proposed) -> None:
    """The log record of the unresolved row that an existing proposal superseded."""
    assert made.superseded_unresolved is not None
    with hand.db.read() as conn:
        gone = proposals.get(conn, made.superseded_unresolved)
    if gone is not None:
        cmd_propose._log(hand, gone)


# --- --dry-run --------------------------------------------------------------------------------


def _dry_run(inv: Invocation, cfg: config.Config, skill: str, path: str) -> int:
    """The propose dry-run object for the row's candidate; nothing is written."""
    args = inv.args
    db = store.open_store(read_only=True)
    if db is None:
        raise CliError("not_found")
    tctx = resolve.build_context(cfg)
    _, context_paths = cmd_propose.normalize_paths(args, tctx.home)
    screen = prepare.Screen.of(cfg)
    tier: str | None = None
    warnings: tuple[str, ...] = ()
    with db, db.read() as conn:
        row = proposals.get(conn, proposals.resolve_ref(conn, args.proposal_id))
        if row is None:
            raise CliError("not_found")
        if row.state != "unresolved":
            raise CliError("refused.not_ready", state=row.state, expected=["unresolved"])
        decision = proposals.decide_resolve(conn, row, path)
    if decision.kind == "existing":
        action = "existing"
        assert decision.proposal is not None
        tier = decision.proposal.data["tier"]
    else:
        draft.check_version()
        explicit = cmd_propose._Explicit(tctx, screen, context_paths)
        _info, opened, refusal, _context, warnings = _checked(
            tctx, screen, explicit, path, context_paths
        )
        action = "refused" if refusal is not None else "draft"
        if opened is not None:
            tier = opened.tier
            cmd_propose._Launch(cfg, skill, None, dry_run=True).ready()
    candidate_id = str(row.data["candidate_id"])
    document = {
        "dry_run": True,
        "candidates": [
            {"candidate_id": candidate_id, "target_path": path, "tier": tier, "action": action}
        ],
        "launch": cmd_propose.launch_document(cfg, skill),
        "warnings": ["context_skipped"] if "context_skipped" in warnings else [],
    }
    if inv.json:
        inv.emit(document)
    else:
        inv.say(f"{candidate_id} {action} {render.escape_line(path)} {tier or '-'}")
    return 0


# --- the command ------------------------------------------------------------------------------


def run(inv: Invocation) -> int:
    args = inv.args
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    cfg = config.load(strict=True)
    skill = draft.check_skill_flag(None, cfg)
    cmd_propose.check_draft_tools(cfg)
    tctx = resolve.build_context(cfg)
    path, context_paths = cmd_propose.normalize_paths(args, tctx.home)
    assert path is not None
    if inv.dry_run:
        return _dry_run(inv, cfg, skill, path)
    with store.open_store() as db:
        # apply and drafting-session recovery runs first (never under --dry-run)
        recovered = recovery.recover_all(db, statedir.StateDir(db.path.parent), cfg)
        for warning in recovered.warnings:
            inv.note(f"warning: {warning}")
        for note in recovered.notes:
            inv.note(note)
        with db.read() as conn:
            ref = proposals.resolve_ref(conn, args.proposal_id)
        hand = cmd_propose.Hand(db, cfg, inv)
        # The keyed lookup comes first: an existing proposal wins before the target is read.
        done = proposals.resolve_existing(db, ref, path)
        if done is not None:
            _log_superseded(hand, done)
            return _emit(inv, done.proposal, ())
        draft.check_version()  # step 3: claude-session, only when a model may run
        screen = prepare.Screen.of(cfg)
        explicit = cmd_propose._Explicit(tctx, screen, context_paths)
        info, opened, refusal, context, warnings = _checked(
            tctx, screen, explicit, path, context_paths
        )
        plan = None if refusal is not None else cmd_propose._Launch(cfg, skill, None).ready()
        made = proposals.adopt_resolved(
            db,
            ref,
            info=info,
            slot=proposals.SlotPolicy("manual", cfg.get("limits.drafts_per_day")),
        )
        if made.kind == "existing":  # a concurrent writer created the key in the meantime
            _log_superseded(hand, made)
            return _emit(inv, made.proposal, ())
        row = made.proposal
        if row.state != "drafting":
            cmd_propose._log(hand, row)
            assert refusal is not None
            raise refusal
        assert made.lease is not None and opened is not None and plan is not None
        lease, (launch, gate) = made.lease, plan
        candidate = proposals.candidate_of(row)
        budget = parse.ParseBudget()

        def build() -> prepare.Prepared:
            return prepare.Prepared(
                db=db,
                row=row,
                lease=lease,
                candidate=candidate,
                resolved=opened,
                context=context,
                warnings=warnings,
                launch=launch,
                gate=gate,
                cfg=cfg,
                budget=budget,
                labels=(),
                model=None,
            )

        out = cmd_propose._hand_off(hand, row, lease, warnings, build)
    if out.error is not None:
        raise out.error
    assert out.row is not None
    return _emit(inv, out.row, warnings)


COMMAND = Command(
    name="resolve",
    help="give an unresolved proposal its target",
    order=20,
    configure=configure,
    run=run,
    flags=STATE_CHANGING,
    check=check,
)
