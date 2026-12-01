"""``propose``: draft proposals for one retro's candidates, up to the model step.

``docs/interface.md`` (propose, Order of checks) is normative. This module runs steps 1 to 10
for every selected candidate: flags and config, versions, the retro and the candidate, the dedupe
lookup, target resolution, the target checks, the secret screen, context files, the launch plan
check and the one transaction that inserts the row, reserves the slot (the daily limit) and takes
the lease. It stores ``unresolved`` and ``refused`` rows itself (no model runs for them) and hands
a ``drafting`` row to ``_hand_off``: step 11 the ``pre-draft`` hooks, steps 12 and 13 the
``model_step`` (stage, run, validate, store, ``--again`` promotion), step 14 the ``post-attention``
hook-point. ``cmd_resolve`` reuses the hand-off.

Fail closed: a target or an explicit context file with a secret, outside its tier or failing a
check is refused before any session starts; an explicit context failure exits 20 for the
candidates that reach step 7 and stores no row for them. Nothing the retro, a hint or a file
contains is echoed: output carries ids, closed words, and paths escaped through ``render``.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import (
    audit,
    config,
    draft,
    gateway,
    hooks,
    idgrammar,
    leases,
    parse,
    prepare,
    proposals,
    recovery,
    render,
    resolve,
    retention,
    retro,
    scratch,
    session,
    sigexit,
    statedir,
    store,
    targets,
)
from ..errors import CliError, usage
from .base import STATE_CHANGING, Command, Invocation

MAX_CONTEXT_FILES = prepare.MAX_CONTEXT_FILES
MAX_USER_LABELS = 60
"""A proposal holds at most 64 labels; four are the tool's own."""
SYSTEM_LABELS = ("owner=self-improve", "kind=improve")


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("retro_id", metavar="RETRO_ID", type=idgrammar.retro_id_arg)
    parser.add_argument(
        "--candidate", action="append", default=[], metavar="cN", type=idgrammar.candidate_arg
    )
    parser.add_argument("--all", action="store_true", help="draft every candidate")
    parser.add_argument("--target", metavar="PATH", type=idgrammar.path_arg("--target"))
    parser.add_argument(
        "--context-file",
        action="append",
        default=[],
        metavar="PATH",
        type=idgrammar.path_arg("--context-file"),
    )
    parser.add_argument("--again", action="store_true")
    parser.add_argument("--skill", metavar="NAME", type=idgrammar.skill_arg)
    parser.add_argument("--mode", default="headless", type=idgrammar.mode_arg)
    parser.add_argument("--model", metavar="M", type=idgrammar.model_arg)
    parser.add_argument(
        "--label", action="append", default=[], metavar="K=V", type=idgrammar.label_arg
    )
    parser.add_argument("--allow-superseded", action="store_true")


def check(args: argparse.Namespace) -> None:
    if args.all == bool(args.candidate):
        raise usage("--candidate", "Give exactly one of --candidate and --all.")
    if len(set(args.candidate)) != len(args.candidate):
        raise usage("--candidate", "A candidate was given twice.")
    if args.target is not None and (args.all or len(args.candidate) != 1):
        raise usage("--target", "--target needs exactly one --candidate.")
    if len(args.context_file) > MAX_CONTEXT_FILES:
        raise usage("--context-file", "At most 4 --context-file flags.")


def error_document(error: CliError) -> dict[str, Any]:
    """``propose --json`` prints its result object even on a non-zero exit."""
    result = getattr(error, "propose_result", None)
    if isinstance(result, dict):
        return result
    return {"proposals": [], "skipped": [], "warnings": [], "error": error.body()}


# --- the model step (a seam) ------------------------------------------------------------------

model_step: prepare.ModelStep = session.draft_step
"""Steps 12 and 13: stage, start, adopt, collect, validate and store (``session.draft_step``,
which ends in ``artifact.artifact_step``). The ``--again`` promotion happens inside the transition
that stores ``ready``. Tests replace it."""


def check_draft_tools(cfg: config.Config) -> None:
    """Refuse a ``draft.tools`` name the permission profile denies (``config_invalid``, exit 2).

    Same condition and shape as ``validate``'s ``config`` check; it runs with the config checks,
    before any retro read or row, also under ``--dry-run``.
    """
    if draft.denied_draft_tools(cfg):
        raise CliError(
            "config_invalid",
            "draft.tools names a tool the permission profile denies.",
            field="draft.tools",
        )


# --- one call ---------------------------------------------------------------------------------


class _Launch:
    """Skill preflight, profile read and launch plan check: run once per call, failure included.

    Under ``--dry-run`` nothing is written to the state directory: it is only checked when it
    exists, and the plan check's placeholder files live in a private temporary directory that is
    removed again.
    """

    def __init__(
        self, cfg: config.Config, skill: str, model: str | None, *, dry_run: bool = False
    ) -> None:
        self.cfg, self.skill, self.model, self.dry_run = cfg, skill, model, dry_run
        self._result: tuple[draft.Launch, draft.LaunchGate] | CliError | None = None

    def ready(
        self, tick: Callable[[], None] | None = None
    ) -> tuple[draft.Launch, draft.LaunchGate]:
        if self._result is None:
            try:
                pre = draft.skill_preflight(self.cfg, self.skill)
                profile = draft.read_profile(draft.profile_path(self.cfg, pre), bundled=pre.bundled)
                launch = draft.launch_of(self.cfg, pre, profile, model=self.model)
                if self.dry_run:
                    statedir.existing_state_dir()  # the safety checks only; creates nothing
                    gate = self._private_gate(launch)
                else:
                    gate = draft.LaunchGate(launch, statedir.ensure_state_dir())
                    gate.start_plan(tick)
                self._result = (launch, gate)
            except CliError as exc:
                self._result = exc
        if isinstance(self._result, CliError):
            raise self._result
        return self._result

    def _private_gate(self, launch: draft.Launch) -> draft.LaunchGate:
        with scratch.private_state("self-improve-dry-") as state:
            gate = draft.LaunchGate(launch, state)
            with contextlib.suppress(CliError):
                gate.start_plan()  # a failure is cached in the gate and raised again below
        gate.start_plan()  # raises the cached failure, if any
        return gate


class _Explicit:
    """The explicit ``--context-file`` files: opened once per call, at the first candidate that
    reaches step 7 with a target that passed its checks; the files or the failure are cached."""

    def __init__(self, tctx: resolve.TargetContext, screen: prepare.Screen, paths: tuple[str, ...]):
        self.tctx, self.screen, self.paths = tctx, screen, paths
        self._result: tuple[prepare.ContextFile, ...] | CliError | None = None

    def files(self) -> tuple[prepare.ContextFile, ...]:
        if self._result is None:
            try:
                self._result = prepare.explicit_context(self.tctx, self.screen, self.paths)
            except CliError as exc:
                self._result = exc
        if isinstance(self._result, CliError):
            raise self._result
        return self._result


@dataclass(frozen=True)
class Hand:
    """What steps 11 to 14 need of a call (``propose`` and ``resolve`` share them)."""

    db: store.Store
    cfg: config.Config
    inv: Invocation
    tick: Callable[[], None] | None = None
    """``scan``'s renewal of its own lease, called with every proposal-lease renewal."""
    on_signal: Callable[[sigexit.SignalExit], None] | None = None
    """``scan``'s record of a signal the ``post-attention`` hook swallowed (see ``_attention``)."""


class ScanFiltered(Exception):
    """``scan`` only: the candidate's target is not ordinary or failed a check at step 7. No row,
    no slot, no model run."""


class ScanStop(Exception):
    """``scan`` only: ``admit`` refused the candidate; ``kind`` is ``capped`` or ``deferred``."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class ScanMode:
    """What ``scan`` changes in the flow (everything else is shared with ``propose``)."""

    admit: Callable[[], None]
    """Called after step 7 and before step 8 for a candidate that would run a model: raises
    ``ScanStop`` when a budget, the per-retro cap or the deadline forbids it."""
    run_timeout: Callable[[], float]
    """Seconds: ``min(draft.timeout, time left)``, asked when the run is prepared."""
    slot: proposals.SlotPolicy
    tick: Callable[[], None]
    on_signal: Callable[[sigexit.SignalExit], None]


@dataclass
class Call:
    args: argparse.Namespace
    cfg: config.Config
    tctx: resolve.TargetContext
    screen: prepare.Screen
    db: store.Store | None
    retro: retro.Retro
    flag_path: str | None
    context_paths: tuple[str, ...]
    explicit: _Explicit
    labels: list[str]
    launch: _Launch
    budget: parse.ParseBudget
    inv: Invocation
    dry_run: bool
    scan: ScanMode | None = None

    @property
    def hand(self) -> Hand:
        assert self.db is not None
        if self.scan is None:
            return Hand(self.db, self.cfg, self.inv)
        return Hand(self.db, self.cfg, self.inv, self.scan.tick, self.scan.on_signal)


@dataclass
class Outcome:
    candidate_id: str
    action: str = "existing"
    """``draft``, ``unresolved``, ``refused`` or ``existing`` (the dry-run vocabulary)."""
    row: proposals.Proposal | None = None
    error: CliError | None = None
    target_path: str | None = None
    tier: str | None = None
    warnings: tuple[str, ...] = ()


@dataclass
class Result:
    outcomes: list[Outcome] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def normalize_paths(args: argparse.Namespace, home: str) -> tuple[str | None, tuple[str, ...]]:
    cwd = gateway.cwd()
    flag = (
        None
        if args.target is None
        else targets.normalize_target(args.target, home=home, cwd=cwd, field="--target")
    )
    paths = tuple(
        targets.normalize_target(p, home=home, cwd=cwd, field="--context-file")
        for p in args.context_file
    )
    if len(set(paths)) != len(paths):
        raise usage("--context-file", "A context file was given twice.")
    if flag is not None and flag in paths:
        raise usage("--context-file", "The target cannot also be a context file.")
    return flag, paths


def _labels(args: argparse.Namespace) -> list[str]:
    if len(args.label) > MAX_USER_LABELS:
        raise usage("--label", "Too many --label flags.")
    return list(args.label)


def _system_labels(retro_id: str, candidate_id: str) -> list[str]:
    return [f"retro={retro_id}", f"candidate={candidate_id}", *SYSTEM_LABELS]


def _select(args: argparse.Namespace, found: retro.Retro) -> list[str]:
    if not args.all:
        return sorted(set(args.candidate), key=lambda c: int(c[1:]))
    ids: list[str] = []
    for item in found.candidates:
        cid = item["id"]
        if not isinstance(cid, str) or idgrammar.CANDIDATE_RE.fullmatch(cid) is None:
            raise CliError("failed.session_audit_error")
        ids.append(cid)
    if len(ids) > retro.CANDIDATES_MAX:
        raise CliError("failed.session_audit_error")
    if not ids:
        raise CliError("nothing_to_do.no_candidates")
    return sorted(ids, key=lambda c: int(c[1:]))


def _prior_source(call: Call, candidate_id: str, path: str) -> str | None:
    """The ``source`` of the newest row of this candidate for ``path`` (an ``--again`` reuse)."""
    if call.db is None:
        return None
    with call.db.read() as conn:
        row = conn.execute(
            "SELECT source FROM proposals WHERE retro_id = ? AND candidate_id = ? AND "
            "target_path = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (call.retro.id, candidate_id, path),
        ).fetchone()
    return None if row is None else row[0]


def _opener(
    call: Call,
    snapshot: dict[str, Any],
    path: str,
    resolved_path: str | None,
    candidate_id: str,
) -> tuple[str, Any]:
    """``(source, opener)`` for the target ``path`` the lookup chose."""
    tctx = call.tctx
    if call.flag_path is not None and path == call.flag_path:
        return "flag", lambda: resolve.resolve_flag(tctx, path)
    if resolved_path is not None and path == resolved_path:

        def through_config() -> resolve.Resolved:
            found = resolve.resolve_hint(tctx, snapshot["target_class"], snapshot["target_hint"])
            if isinstance(found, resolve.Unresolved):
                raise prepare.refused_error("missing")
            return found

        return "config", through_config
    prior = _prior_source(call, candidate_id, path)
    if prior == "config":
        # The entry that named this file no longer names it: refuse rather than widen.
        def unconfigured() -> resolve.Resolved:
            raise prepare.refused_error(resolve.UNCONFIGURED_RULE)

        return "config", unconfigured
    return ("resolve" if prior == "resolve" else "flag"), lambda: resolve.resolve_flag(tctx, path)


def _lookup(
    call: Call, candidate_id: str, target: str | None, resolved: str | None
) -> proposals.Decision:
    if call.db is None:  # --dry-run before the store exists: nothing to find
        return proposals.Decision(
            "create", target=target if target is not None else resolved, again=call.args.again
        )
    return proposals.lookup(
        call.db,
        call.retro.id,
        candidate_id,
        target=target,
        resolved=resolved,
        again=call.args.again,
    )


def _decision_ids(hand: Hand, hook_ids: tuple[str, ...]) -> list[str]:
    """The ``--decision-id`` values, then a hook's, without repeats (at most the log's cap)."""
    merged = list(dict.fromkeys([*hand.inv.decision_ids, *hook_ids]))
    return merged[: audit.MAX_DECISION_IDS]


def _log(hand: Hand, row: proposals.Proposal, hook_ids: tuple[str, ...] = ()) -> None:
    if not retention.log_entered(row, hand.inv.actor, _decision_ids(hand, hook_ids)):
        hand.inv.note("warning: the log record could not be written")


def _candidate(call: Call, candidate_id: str) -> Outcome:
    """Steps 4 to 10 for one candidate. Raises ``CliError`` for the candidate's failure."""
    snapshot = call.retro.snapshot(candidate_id)
    if snapshot is None:
        raise CliError("not_found", retro_id=call.retro.id, candidate_id=candidate_id)
    matched = resolve.match_hint(call.tctx, snapshot["target_class"], snapshot["target_hint"])
    resolved_path = None if isinstance(matched, resolve.Unresolved) else matched[1]
    # Step 5: the dedupe lookup (a live drafting match is already_running; another is returned).
    decision = _lookup(call, candidate_id, call.flag_path, resolved_path)
    if decision.kind == "existing":
        assert decision.proposal is not None
        return _existing(decision.proposal)
    path = decision.target
    if path is not None and path in call.context_paths:
        raise usage("--context-file", "The target cannot also be a context file.")
    info: proposals.TargetInfo | None = None
    refusal: CliError | None = None
    opened: resolve.Resolved | None = None
    context: tuple[prepare.ContextFile, ...] = ()
    warnings: tuple[str, ...] = ()
    if path is not None:
        # Steps 6 and 7: the checks, the tier, the secret screen, the bytes read once.
        source, opener = _opener(call, snapshot, path, resolved_path, candidate_id)
        try:
            opened = prepare.checked_target(call.tctx, opener, call.screen)
        except CliError as exc:
            stale = exc.details.get("reason") == "stale"
            if not prepare.is_refusal(exc) and not (call.scan is not None and stale):
                raise
            if call.scan is not None:  # (a file that changed while read is filtered, too)
                raise ScanFiltered from None  # a refusal or a failed check: filtered, not stored
            refusal = exc
        if refusal is not None:
            info = proposals.TargetInfo(
                path,
                "refused",
                source,  # type: ignore[arg-type]
                context_paths=call.context_paths,
                refused_reason=str(refusal.details["reason"]),
                refusal=prepare.refusal_object(refusal),
            )
        else:
            assert opened is not None
            info = proposals.TargetInfo(
                path,
                opened.tier,  # type: ignore[arg-type]
                source,  # type: ignore[arg-type]
                sha256=opened.opened.identity.sha256,
                size=opened.opened.identity.size,
                context_paths=call.context_paths,
            )
            if call.scan is not None and info.tier != "ordinary":
                raise ScanFiltered  # scan drafts only the ordinary tier, recomputed here
            explicit = call.explicit.files()  # step 7: exit 20 for this candidate, no row
            auto, warnings = prepare.automatic_context(
                call.tctx, call.screen, opened.path, explicit
            )
            context = (*explicit, *auto)
    drafts = info is not None and refusal is None
    if call.scan is not None and drafts:
        call.scan.admit()  # a budget, the per-retro cap or the deadline (before step 8)
    if call.dry_run:
        if drafts:
            call.launch.ready()  # step 8
        action = "draft" if drafts else ("refused" if refusal is not None else "unresolved")
        return Outcome(
            candidate_id,
            action,
            target_path=None if info is None else info.path,
            tier=None if info is None else info.tier,
            warnings=warnings,
        )
    launch = gate = None
    if drafts:
        scan_tick = None if call.scan is None else call.scan.tick
        launch, gate = call.launch.ready(scan_tick)  # step 8 (once per call, failure included)
        if scan_tick is not None:
            scan_tick()  # the check can be slow: renew (or stop) before the row and the slot
    # Step 10: one transaction: re-check, slot, insert, lease.
    assert call.db is not None
    made = proposals.propose(
        call.db,
        retro_id=call.retro.id,
        retro_key=call.retro.key,
        candidate_id=candidate_id,
        candidate=snapshot,
        target=call.flag_path,
        resolved=resolved_path,
        info=info,
        again=call.args.again,
        labels=[*_system_labels(call.retro.id, candidate_id), *call.labels],
        slot=(
            call.scan.slot
            if call.scan is not None
            else proposals.SlotPolicy("manual", call.cfg.get("limits.drafts_per_day"))
        ),
    )
    row = made.proposal
    if made.kind == "existing":
        return _existing(row)
    if row.state != "drafting":
        _log(call.hand, row)
        out = Outcome(candidate_id, row.state, row, warnings=warnings)
        if row.state == "refused" and refusal is not None:
            out.error = refusal
        return out
    assert made.lease is not None and opened is not None and launch is not None and gate is not None
    lease = made.lease

    def build() -> prepare.Prepared:
        assert call.db is not None
        run_launch = launch
        if call.scan is not None:  # a scan run gets min(draft.timeout, time left)
            run_launch = dataclasses.replace(launch, timeout=call.scan.run_timeout())
        return prepare.Prepared(
            db=call.db,
            row=row,
            lease=lease,
            candidate=snapshot,
            resolved=opened,
            context=context,
            warnings=warnings,
            launch=run_launch,
            gate=gate,
            cfg=call.cfg,
            budget=call.budget,
            labels=tuple(call.labels),
            model=call.args.model,
            tick=None if call.scan is None else call.scan.tick,
        )

    def rearm(prepared: prepare.Prepared) -> None:
        # The hooks took time: a scan run gets min(draft.timeout, time left) as of now, and none
        # starts with under a minute left (``run_timeout`` raises then).
        if call.scan is not None:
            prepared.launch = dataclasses.replace(prepared.launch, timeout=call.scan.run_timeout())

    return _hand_off(call.hand, row, lease, warnings, build, rearm)


def run_candidate(call: Call, candidate_id: str) -> Outcome:
    """Steps 4 to 14 for one candidate (``scan`` calls this; it raises for a pre-row failure)."""
    return _candidate(call, candidate_id)


def _existing(row: proposals.Proposal) -> Outcome:
    data = row.data
    return Outcome("", "existing", row, target_path=data["target_path"], tier=data["tier"])


def _pre_draft(
    hand: Hand, row: proposals.Proposal, lease: leases.Lease, prepared: prepare.Prepared
) -> hooks.HookResult:
    """Step 11: the ``pre-draft`` hooks, with the proposal's lease renewed while they run."""

    def beat() -> None:
        if leases.renew(hand.db, lease) is None:
            raise session.LeaseLost
        if hand.tick is not None:
            hand.tick()

    return hooks.run_pre_draft(
        hand.cfg,
        row,
        candidate=prepared.candidate,
        tier=prepared.resolved.tier,
        model=prepared.launch.model,
        revision=int(row.data["runs"]) + 1,
        tick=beat,
    )


HOOK_ERRORS = {
    "veto": ("hook_vetoed", "vetoed.hook_vetoed"),
    "escalate": ("hook_escalated", "needs_human.hook_escalated"),
}


def _hand_off(
    hand: Hand,
    row: proposals.Proposal,
    lease: leases.Lease,
    warnings: tuple[str, ...],
    build: Callable[[], prepare.Prepared],
    rearm: Callable[[prepare.Prepared], None] | None = None,
) -> Outcome:
    """Everything after the commit of step 10 up to the end of ``model_step`` (steps 11 to 14).

    The row is ``drafting`` and leased from the commit on, so every failure in here ends it
    ``failed``: a signal as ``interrupted``, any other exception as ``session_not_started``
    (that candidate's ``internal`` error). Step 11 runs the ``pre-draft`` hooks first: a veto
    ends the row ``failed (hook_vetoed)`` and an escalation ``failed (hook_escalated)``, no model
    runs and the reserved slot stays used. A ``CliError`` of ``model_step`` itself is trusted to
    have finished the row. Step 14: ``post-attention`` fires (a hook-point, issue #40) when the
    row ended ``ready`` or ``failed``.
    """
    out = Outcome(row.data["candidate_id"], "draft", warnings=warnings)
    started = False
    lost = False
    hook_ids: tuple[str, ...] = ()
    try:
        _log(hand, row)
        prepared = build()
        verdict = _pre_draft(hand, row, lease, prepared)
        hook_ids = verdict.decision_ids
        for warning in verdict.warnings:
            hand.inv.note(f"warning: {warning}")
        if verdict.verdict != "continue":
            reason, error = HOOK_ERRORS[verdict.verdict]
            _fail_row(hand, row, lease, reason)
            out.error = CliError(error)
        else:
            if rearm is not None:
                rearm(prepared)  # raises when the run must not start (a scan deadline)
            started = True
            model_step(prepared)
    except session.LeaseLost:
        # A lost lease before the run (a hook heartbeat): the new holder settles the row, which
        # stays ``drafting`` or is settled by that holder; nothing is written, logged or fired
        # here (a recovery fire of a row another process settled would be a double fire).
        out.error = CliError("refused.already_running")
        lost = True
    except CliError as exc:
        if started:
            out.error = exc
        else:
            _fail_row(hand, row, lease, "session_not_started")
            out.error = CliError("internal")
    except Exception:
        _fail_row(hand, row, lease, "session_not_started")
        out.error = CliError("internal")
    except BaseException:  # SignalExit, KeyboardInterrupt, SystemExit: the process is ending
        _fail_row(hand, row, lease, "interrupted")
        raise
    with hand.db.read() as conn:
        out.row = proposals.get(conn, row.id)
    if not lost and out.row is not None and out.row.state != "drafting":
        _log(hand, out.row, hook_ids)
        _attention(hand, out.row)
    return out


ATTENTION_REASONS = {"ready": "proposal_ready", "failed": "draft_failed"}


def _attention(hand: Hand, row: proposals.Proposal) -> None:
    """Step 14: ``post-attention`` for a row that entered ``ready`` or ``failed`` (best effort).
    ``hand.tick`` (``scan``'s lease renewal) runs while the hook does. A signal during the hook
    is not lost: the stored result is what the command reports, but under ``scan`` the signal is
    handed to ``hand.on_signal`` and the scan stops before its next candidate with its exit code."""
    reason = ATTENTION_REASONS.get(row.state)
    if reason is None:
        return
    try:
        hooks.fire_post_attention(hand.cfg, row, reason, hand.tick)
    except Exception:  # noqa: BLE001  # best effort
        pass
    except sigexit.SignalExit as stop:
        if hand.on_signal is not None:
            hand.on_signal(stop)


def _fail_row(hand: Hand, row: proposals.Proposal, lease: leases.Lease, reason: str) -> None:
    """``drafting`` to ``failed`` and release the lease; never raises (the original error wins)."""
    with contextlib.suppress(Exception):
        with hand.db.write() as tx:
            proposals.transition(tx, row.id, "draft_failed", lease=lease, reason=reason)
    with contextlib.suppress(Exception):
        leases.release(hand.db, lease)


def execute(call: Call, candidates: list[str]) -> Result:
    """Every selected candidate, in order. The first ``daily_limit`` ends the attempts: it is
    that candidate's error and every later candidate is skipped (``daily_limit``)."""
    result = Result()
    for index, cid in enumerate(candidates):
        try:
            out = _candidate(call, cid)
        except CliError as exc:
            out = Outcome(cid, "error", error=exc)
        except Exception:  # a bug in one candidate must not lose the rows of the others
            out = Outcome(cid, "error", error=CliError("internal"))
        if not out.candidate_id:
            out.candidate_id = cid
        result.outcomes.append(out)
        if out.error is not None and out.error.details.get("reason") == "daily_limit":
            result.skipped = [
                {"candidate": later, "reason": "daily_limit"} for later in candidates[index + 1 :]
            ]
            break
    return result


# --- output -----------------------------------------------------------------------------------


def _first_error(result: Result) -> CliError | None:
    return next((o.error for o in result.outcomes if o.error is not None), None)


def _proposal_object(out: Outcome) -> dict[str, Any]:
    assert out.row is not None
    obj = proposals.to_object(out.row)
    obj["warnings"] = list(out.warnings)
    return obj


def _result_document(result: Result, error: CliError | None) -> dict[str, Any]:
    stored = [o for o in result.outcomes if o.row is not None]
    warnings = ["context_skipped"] if any("context_skipped" in o.warnings for o in stored) else []
    return {
        "proposals": [_proposal_object(o) for o in stored],
        "skipped": result.skipped,
        "warnings": warnings,
        "error": None if error is None else error.body(),
    }


def launch_document(cfg: config.Config, skill: str) -> dict[str, Any]:
    """The ``launch`` object of a dry-run document (``propose`` and ``resolve``)."""
    return {
        "skill": skill,
        "mode": "headless",
        "sandbox": cfg.get("draft.sandbox"),
        "tools": list(cfg.get("draft.tools")),
    }


def _dry_run_document(call: Call, result: Result, skill: str) -> dict[str, Any]:
    skipped = any("context_skipped" in o.warnings for o in result.outcomes)
    warnings = ["context_skipped"] if skipped else []
    return {
        "dry_run": True,
        "candidates": [
            {
                "candidate_id": o.candidate_id,
                "target_path": o.target_path,
                "tier": o.tier,
                "action": o.action,
            }
            for o in result.outcomes
        ],
        "launch": launch_document(call.cfg, skill),
        "warnings": warnings,
    }


def _say_result(inv: Invocation, result: Result) -> None:
    for out in result.outcomes:
        if out.row is None:
            continue
        d = out.row.data
        reason = f" ({d['reason']})" if d["reason"] else ""
        inv.say(render.escape_line(f"{out.row.id} {d['candidate_id']} {d['state']}{reason}"))
    for item in result.skipped:
        inv.say(render.escape_line(f"{item['candidate']} skipped ({item['reason']})"))


def _say_dry_run(inv: Invocation, result: Result) -> None:
    for out in result.outcomes:
        where = "-" if out.target_path is None else render.escape_line(out.target_path)
        inv.say(f"{out.candidate_id} {out.action} {where} {out.tier or '-'}")


# --- the command ------------------------------------------------------------------------------


def run(inv: Invocation) -> int:
    args = inv.args
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    # Step 1: flags, config, paths.
    cfg = config.load(strict=True)
    skill = draft.check_skill_flag(args.skill, cfg)
    check_draft_tools(cfg)
    labels = _labels(args)
    tctx = resolve.build_context(cfg)
    flag_path, context_paths = normalize_paths(args, tctx.home)
    db: store.Store | None = None
    try:
        if inv.dry_run:
            db = store.open_store(read_only=True)  # creates nothing
        else:
            db = store.open_store()
            # apply and drafting-session recovery runs first (never under --dry-run)
            recovered = recovery.recover_all(db, statedir.StateDir(db.path.parent), cfg)
            for warning in recovered.warnings:
                inv.note(f"warning: {warning}")
            for note in recovered.notes:
                inv.note(note)
        # Step 3: versions.
        draft.check_version()
        retro.check_version()
        # Step 4: the retro (once per call), then every selected candidate.
        found = retro.read_retro(args.retro_id, allow_superseded=args.allow_superseded)
        candidates = _select(args, found)
        screen = prepare.Screen.of(cfg)
        explicit = _Explicit(tctx, screen, context_paths)
        call = Call(
            args=args, cfg=cfg, tctx=tctx, screen=screen, db=db, retro=found,
            flag_path=flag_path, context_paths=context_paths, explicit=explicit,
            labels=labels, launch=_Launch(cfg, skill, args.model, dry_run=inv.dry_run),
            budget=parse.ParseBudget(), inv=inv, dry_run=inv.dry_run,
        )  # fmt: skip
        result = execute(call, candidates)
    finally:
        if db is not None:
            db.close()
    error = _first_error(result)
    if inv.dry_run:
        if error is not None:
            raise error
        document = _dry_run_document(call, result, skill)
        if inv.json:
            inv.emit(document)
        else:
            _say_dry_run(inv, result)
        return 0
    document = _result_document(result, error)
    if inv.json and error is None:
        inv.emit(document)
    elif not inv.json:
        _say_result(inv, result)
    if error is not None:
        error.propose_result = document  # type: ignore[attr-defined]
        raise error
    return 0


COMMAND = Command(
    name="propose",
    help="draft proposals for a retro's candidates",
    order=10,
    configure=configure,
    run=run,
    flags=STATE_CHANGING,
    check=check,
    error_document=error_document,
)
