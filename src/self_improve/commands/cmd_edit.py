"""``edit``: revise a proposal by resuming its drafting session.

``docs/interface.md`` (edit, Proposal lifecycle) is normative; the step numbers below are the
interface's. Steps 1 to 11 are this module, steps 12 and 13 are ``revise.revise_step``, step 14
is here again. A refusal or failure before step 12 leaves the proposal untouched; a failed run
records ``last_revision_error`` and nothing else; only a validated edit (or a target that
changed during the run: ``stale``) changes the state.

The reviewer's instruction is read and checked first (exit 2) and travels only in the prompt
file. The drafting session is resumed only when ``status`` shows it is this proposal's own
(``revise.stored_session``). The ``pre-draft`` hook runs after the slot is reserved and before
the run is recorded, with ``revision = runs + 1``; a veto or an escalation leaves the proposal
unchanged and keeps the slot.
"""

from __future__ import annotations

import argparse
import contextlib
from collections.abc import Callable

from .. import (
    applyflow,
    config,
    draft,
    idgrammar,
    leases,
    parse,
    prepare,
    proposals,
    recovery,
    render,
    resolve,
    retention,
    revise,
    session,
    statedir,
    store,
)
from ..errors import CliError
from . import cmd_propose
from .base import STATE_CHANGING, Command, Invocation

SESSION_GONE_HINT = "hint: the drafting session is gone; run propose --again to draft a new one"


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    # Instructions are never an argument: a file path, or - for standard input.
    parser.add_argument(
        "--prompt-file", required=True, metavar="PATH|-", type=idgrammar.prompt_file_arg
    )


# --- steps 4 and 5 -----------------------------------------------------------------------------

EDITABLE = ("ready", "no_change")


def _check_state(row: proposals.Proposal) -> None:
    if row.state in EDITABLE:
        return
    if row.state in ("applied", "undone", "rejected"):
        raise CliError("not_found.already_in_state", state=row.state)
    raise CliError("refused.not_ready", state=row.state, expected=list(EDITABLE))


def _check_cap(row: proposals.Proposal, cfg: config.Config) -> None:
    if int(row.data["runs"]) - 1 >= int(cfg.get("limits.revisions")):
        raise CliError("refused.revision_limit")


def _check_row(
    row: proposals.Proposal, cfg: config.Config, free: Callable[[], None] | None = None
) -> None:
    """Steps 4 and 5: the state, then ``free`` (a live lease or an apply is ``already_running``),
    then the revision cap. A caller that holds the lease passes no ``free``."""
    _check_state(row)
    if free is not None:
        free()
    _check_cap(row, cfg)


# --- steps 7 and 8 -----------------------------------------------------------------------------


def _checked(
    tctx: resolve.TargetContext, screen: prepare.Screen, row: proposals.Proposal
) -> tuple[resolve.Resolved, tuple[prepare.ContextFile, ...], tuple[str, ...]]:
    """Step 7 (the stored path through the safe open, the target checks, the tier and the
    secret screen; one read) and step 8 (the stored context paths read again, the
    ``references`` of a skill derived again; a file that is now refused is skipped, any other
    failure ends the command)."""
    path = row.target_path
    if path is None:
        raise proposals.corrupt()
    if row.data["source"] == "config":
        # removing the entry from the config withdraws what was drafted through it
        resolve.require_entry(tctx, path, str(proposals.candidate_of(row)["target_class"]))
    opened = prepare.checked_target(tctx, lambda: resolve.resolve_flag(tctx, path), screen)
    stored = row.data["context_paths"]
    paths = [] if stored is None else proposals._json_column(stored, list)
    files: list[prepare.ContextFile] = []
    skipped = False
    for item in paths:
        try:
            files.extend(prepare.explicit_context(tctx, screen, [str(item)]))
        except CliError as exc:
            if not prepare.is_refusal(exc):
                raise
            skipped = True
        except ValueError:
            skipped = True
    auto, warnings = prepare.automatic_context(tctx, screen, opened.path, files)
    if skipped:
        warnings = tuple(dict.fromkeys([*warnings, prepare.WARNING_SKIPPED]))
    return opened, (*files, *auto), warnings


# --- output ------------------------------------------------------------------------------------


def _emit(inv: Invocation, row: proposals.Proposal) -> int:
    obj = proposals.to_object(row)
    obj["warnings"] = list(proposals.stored_context_warnings(row))
    if inv.json:
        inv.emit(obj)
    else:
        d = row.data
        inv.say(render.escape_line(f"{row.id} {d['candidate_id']} {d['state']} r{d['revision']}"))
    return 0


# --- --dry-run ---------------------------------------------------------------------------------


def _dry_run(inv: Invocation, cfg: config.Config, skill: str) -> int:
    """The propose dry-run object for the proposal's candidate; nothing is written."""
    db = store.open_store(read_only=True)
    if db is None:
        raise CliError("not_found")
    tctx = resolve.build_context(cfg)
    screen = prepare.Screen.of(cfg)
    with db:
        with db.read() as conn:
            row = proposals.get(conn, proposals.resolve_ref(conn, inv.args.proposal_id))
            if row is None:
                raise CliError("not_found")
            _check_row(row, cfg, lambda: applyflow.check_free(inv, conn, row))
    draft.check_version()
    action, tier, warnings = "draft", None, ()
    try:
        opened, _context, warnings = _checked(tctx, screen, row)
        tier = opened.tier
        cmd_propose._Launch(cfg, skill, None, dry_run=True).ready()
    except CliError as exc:
        if not prepare.is_refusal(exc):
            raise
        action = "refused"
    candidate_id = str(row.data["candidate_id"])
    document = {
        "dry_run": True,
        "candidates": [
            {
                "candidate_id": candidate_id,
                "target_path": row.target_path,
                "tier": tier,
                "action": action,
            }  # fmt: skip
        ],
        "launch": cmd_propose.launch_document(cfg, skill),
        "warnings": ["context_skipped"] if "context_skipped" in warnings else [],
    }
    if inv.json:
        inv.emit(document)
    else:
        inv.say(
            f"{candidate_id} {action} {render.escape_line(row.target_path or '-')} {tier or '-'}"
        )
    return 0


# --- the command -------------------------------------------------------------------------------


def run(inv: Invocation) -> int:
    args = inv.args
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    cfg = config.load(strict=True)  # step 1
    skill = draft.check_skill_flag(None, cfg)
    cmd_propose.check_draft_tools(cfg)
    instruction = revise.read_instruction(args.prompt_file)
    if inv.dry_run:
        return _dry_run(inv, cfg, skill)
    with store.open_store() as db:
        # step 2: apply and drafting-session recovery (never under --dry-run)
        recovered = recovery.recover_all(db, statedir.StateDir(db.path.parent), cfg)
        for warning in recovered.warnings:
            inv.note(f"warning: {warning}")
        for note in recovered.notes:
            inv.note(note)
        draft.check_version()  # step 3
        with db.read() as conn:  # steps 4 and 5
            row = proposals.get(conn, proposals.resolve_ref(conn, args.proposal_id))
            if row is None:
                raise CliError("not_found")
            _check_row(row, cfg, lambda: applyflow.check_free(inv, conn, row))
        lease = leases.acquire(db, row.id)  # step 6
        try:
            return _locked(inv, db, cfg, skill, instruction, row.id, lease)
        finally:
            with contextlib.suppress(Exception):
                leases.release(db, lease)


def _locked(
    inv: Invocation,
    db: store.Store,
    cfg: config.Config,
    skill: str,
    instruction: str,
    proposal_id: str,
    lease: leases.Lease,
) -> int:
    """Steps 7 to 14, with the proposal's lease held."""

    def beat() -> None:
        if leases.renew(db, lease) is None:
            raise session.LeaseLost

    try:
        return _run_locked(inv, db, cfg, skill, instruction, proposal_id, lease, beat)
    except session.LeaseLost:
        raise CliError("refused.already_running") from None


def _run_locked(
    inv: Invocation,
    db: store.Store,
    cfg: config.Config,
    skill: str,
    instruction: str,
    proposal_id: str,
    lease: leases.Lease,
    beat: Callable[[], None],
) -> int:
    with db.read() as conn:  # the state may have moved before the lease was ours
        row = proposals.get(conn, proposal_id)
    if row is None:
        raise CliError("not_found")
    _check_row(row, cfg)
    tctx = resolve.build_context(cfg)
    screen = prepare.Screen.of(cfg)
    opened, context, warnings = _checked(tctx, screen, row)  # steps 7 and 8
    # step 9: the resume plan check
    launch, gate = revise.launch_for(cfg, skill)
    csession_id = str(row.data["csession_id"])
    run = int(row.data["runs"]) + 1
    try:
        status = revise.stored_session(proposal_id, row.data["csession_id"], beat)
        beat()  # the plan check may take as long as the lease: renew before it, tick during it
        gate.resume_plan(csession_id, status.csession_dir, run, beat)
    except CliError as exc:
        if exc.details.get("reason") == "session_gone":
            inv.warn(SESSION_GONE_HINT)
        raise
    # step 10: one manual slot, spent for good
    with db.write() as tx:
        proposals.reserve_slot(tx, proposals.SlotPolicy("manual", cfg.get("limits.drafts_per_day")))
    prepared = prepare.Prepared(
        db=db,
        row=row,
        lease=lease,
        candidate=proposals.candidate_of(row),
        resolved=opened,
        context=context,
        warnings=warnings,
        launch=launch,
        gate=gate,
        cfg=cfg,
        budget=parse.ParseBudget(),
        labels=(),
        model=None,
    )
    # step 11: the pre-draft hook, revision = the run about to start
    hand = cmd_propose.Hand(db, cfg, inv)
    verdict = cmd_propose._pre_draft(hand, row, lease, prepared)
    for warning in verdict.warnings:
        inv.note(f"warning: {warning}")
    if verdict.verdict != "continue":
        raise CliError(cmd_propose.HOOK_ERRORS[verdict.verdict][1])
    # steps 12 and 13
    failure: CliError | None = None
    try:
        revise.revise_step(
            prepared,
            instruction=instruction,
            csession_id=csession_id,
            csession_dir=status.csession_dir,
            run=run,
        )
    except CliError as exc:
        failure = exc
    # step 14
    with db.read() as conn:
        after = proposals.get(conn, proposal_id)
    if after is not None and (
        after.state != row.state or after.data["revision"] != row.data["revision"]
    ):
        cmd_propose._log(hand, after, verdict.decision_ids)  # the lease is still held
        released = False
        with contextlib.suppress(Exception):
            released = leases.release(db, lease)  # the caller's release is then a no-op
        if released and after.state == "ready" and row.state != "ready":
            cmd_propose._attention(hand, after)  # only once the release is confirmed
    if failure is not None:
        raise failure
    assert after is not None
    return _emit(inv, after)


COMMAND = Command(
    name="edit",
    help="revise a proposal with an instruction",
    order=60,
    configure=configure,
    run=run,
    flags=STATE_CHANGING,
)
