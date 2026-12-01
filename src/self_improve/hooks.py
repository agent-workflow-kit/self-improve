"""The hook runner: user commands that watch or veto a step (docs/interface.md, Hooks).

Hooks are configured only in the tool's own config (``hooks.<name>``: a list of ``{cmd, timeout,
async}``). A hook runs as ``sh -c <cmd>`` through the gateway: in its own process group, with the
payload as JSON on standard input, no template substitution (``cmd`` is passed verbatim as one
argument), and the environment ``SELF_IMPROVE_HOOK``, ``SELF_IMPROVE_ID`` and
``SELF_IMPROVE_OBJECT_TYPE`` on top of the caller's environment minus every credential variable
(``secrets.is_masked_name``). The timeout is the hook's own (default 30 s, at most 600 s, checked
by the config loader); past it the whole process group is ended.

This module holds the runner for the *pre* hooks and the ``pre-draft`` payload. The payloads and
firing of the other hooks belong to later issues:

* ``pre-accept`` and ``post-accept`` (issue #36) live in ``accepthooks.py`` (payloads and the
  call sites in ``apply.py``); ``run_post`` below is their best-effort runner;
* ``post-attention`` (issue #40) is built here: ``fire_post_attention`` for a proposal that
  entered ``ready`` or ``failed`` and ``fire_scan_failing`` (issue #38) for a scan streak.

Verdict of a pre hook: exit 0 continues, exit 13 escalates, any other exit status, a timeout, a
death by signal or a shell that cannot start vetoes (fail closed). Hooks run in order; the first
one that does not continue ends the run. Standard output is read up to 64 KiB (``STDOUT_CAP``);
beyond that it is dropped with the warning ``hook_output_cut`` and the hook is not killed for it.
It may be a JSON object with ``decision_id`` (a string or a list of strings of the decision-id
grammar); valid ones are returned for the audit and log data, anything else is discarded. Nothing
a hook prints (standard output or error) is ever kept or echoed.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from . import config, gateway, idgrammar, leases, parse, secrets
from .audit import DECISION_ID_RE, MAX_DECISION_IDS
from .errors import STORED_FAILED_REASONS
from .proposals import Proposal

SHELL = "/bin/sh"
"""The shell hooks run through (``sh -c``). Tests point it at a fake."""
STDOUT_CAP = 64 * 1024
"""Bytes of a hook's standard output that are read (and of its standard error)."""
WARNING_CUT = "hook_output_cut"
JSON_DEPTH = 8
"""A hook's JSON answer nests at most this deep (it is one object with a string or a list)."""

Verdict = Literal["continue", "escalate", "veto"]
Cause = Literal["ok", "exit", "signal", "timeout", "not_started"]

EXIT_ESCALATE = 13


@dataclass(frozen=True)
class HookResult:
    """What the pre hooks decided. Carries closed words and validated ids only, no hook text."""

    verdict: Verdict
    cause: Cause = "ok"
    decision_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def configured(cfg: config.Config, name: str) -> list[dict[str, Any]]:
    """The hooks configured for ``name`` (drop-in lists already appended), possibly none."""
    return list(cfg.get("hooks").get(name, []))


def new_event_id() -> str:
    """``ev-`` plus 26 lowercase base32 characters (the payload's ``event_id``)."""
    import base64

    raw = gateway.random_bytes(17)
    return "ev-" + base64.b32encode(raw).decode("ascii").lower().rstrip("=")[:26]


# --- row-derived fields: one validator for every payload and the env ---------------------------

HOOK_PAYLOAD_INVALID = "hook_payload_invalid"
MAX_LABELS = 64
SCAN_RUN_ID_RE = re.compile(r"sr-[a-z2-7]{8}")
HOOK_NAMES = frozenset({"pre-draft", "pre-accept", "post-accept", "post-attention"})


class PayloadInvalid(ValueError):
    """A stored value that must reach a hook (id, label) does not match its grammar."""


@dataclass(frozen=True)
class RowIds:
    """The row-derived fields of a payload, every one checked against its grammar."""

    proposal_id: str
    labels: tuple[str, ...]
    retro_id: str
    candidate_id: str


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def row_ids(row: Proposal) -> RowIds:
    """The proposal id, ``retro_id``, ``candidate_id`` and ``labels`` of ``row``, or raise
    ``PayloadInvalid``. Labels: a list (or its JSON text) of at most ``MAX_LABELS`` distinct
    strings, each of the label grammar. Stored text never reaches a payload or the environment
    unchecked."""
    try:
        d = row.data
        raw = d["labels"]
        labels = json.loads(raw) if isinstance(raw, str) else raw
        retro_id, candidate_id = d["retro_id"], d["candidate_id"]
    except (KeyError, TypeError, ValueError) as exc:
        raise PayloadInvalid("unreadable row") from exc
    if not _matches(idgrammar.PROPOSAL_ID_RE, row.id):
        raise PayloadInvalid("proposal id")
    if not _matches(idgrammar.RETRO_ID_RE, retro_id):
        raise PayloadInvalid("retro id")
    if not _matches(idgrammar.CANDIDATE_RE, candidate_id):
        raise PayloadInvalid("candidate id")
    if not isinstance(labels, list) or len(labels) > MAX_LABELS:
        raise PayloadInvalid("labels")
    if any(not _matches(idgrammar.LABEL_RE, label) for label in labels):
        raise PayloadInvalid("label")
    if len(set(labels)) != len(labels):
        raise PayloadInvalid("duplicate label")
    return RowIds(row.id, tuple(labels), retro_id, candidate_id)


def checked_row(row: Proposal) -> RowIds | None:
    """``row_ids`` that fails closed: ``None`` and the warning ``hook_payload_invalid`` on standard
    error (the hook does not fire), never an exception."""
    try:
        return row_ids(row)
    except Exception:  # noqa: BLE001  # any corrupt row: no hook, no crash
        print(f"warning: {HOOK_PAYLOAD_INVALID}", file=sys.stderr)
        return None


def _check_env_args(name: str, object_id: str, object_type: str) -> None:
    pattern = {"proposal": idgrammar.PROPOSAL_ID_RE, "scan": SCAN_RUN_ID_RE}.get(object_type)
    if name not in HOOK_NAMES or pattern is None or not _matches(pattern, object_id):
        raise PayloadInvalid("hook environment")


def hook_env(name: str, object_id: str, object_type: str) -> dict[str, str]:
    """The caller's environment without credential variables, plus the three ``SELF_IMPROVE_*``.
    ``PayloadInvalid`` unless ``name``, ``object_type`` and ``object_id`` are of their grammar."""
    _check_env_args(name, object_id, object_type)
    env = {k: v for k, v in os.environ.items() if not secrets.is_masked_name(k)}
    env["SELF_IMPROVE_HOOK"] = name
    env["SELF_IMPROVE_ID"] = object_id
    env["SELF_IMPROVE_OBJECT_TYPE"] = object_type
    return env


def _decision_ids(stdout: str) -> tuple[str, ...]:
    """The valid ``decision_id`` values of a hook's answer; anything unreadable gives ``()``."""
    text = stdout.strip()
    if not text.startswith("{"):
        return ()
    try:
        doc = parse.load_strict_json(text, max_depth=JSON_DEPTH)
    except Exception:  # noqa: BLE001  # a hook's text must never fail the run
        return ()
    if not isinstance(doc, dict):
        return ()
    value = doc.get("decision_id")
    items = [value] if isinstance(value, str) else (value if isinstance(value, list) else [])
    found: list[str] = []
    for item in items:
        if isinstance(item, str) and DECISION_ID_RE.fullmatch(item) and item not in found:
            found.append(item)
        if len(found) == MAX_DECISION_IDS:
            break
    return tuple(found)


def _run_one(
    spec: Mapping[str, Any],
    *,
    name: str,
    object_id: str,
    object_type: str,
    stdin: str,
    tick: Callable[[], None] | None,
) -> tuple[Verdict, Cause, tuple[str, ...], bool]:
    result = gateway.run(
        [SHELL, "-c", str(spec["cmd"])],
        timeout=float(spec["timeout"]),
        stdin=stdin,
        max_output=STDOUT_CAP,
        env=hook_env(name, object_id, object_type),
        cut_output=True,
        tick=tick,
        tick_seconds=float(leases.RENEW_SECONDS),
    )
    if result.error is not None or result.returncode is None:
        return "veto", "not_started", (), False
    if result.timed_out:
        return "veto", "timeout", (), result.cut
    if result.returncode < 0:
        return "veto", "signal", _decision_ids(result.stdout), result.cut
    ids = _decision_ids(result.stdout)
    if result.returncode == 0:
        return "continue", "ok", ids, result.cut
    if result.returncode == EXIT_ESCALATE:
        return "escalate", "exit", ids, result.cut
    return "veto", "exit", ids, result.cut


def run_pre(
    specs: Sequence[Mapping[str, Any]],
    *,
    name: str,
    object_id: str,
    object_type: str,
    payload: Mapping[str, Any],
    tick: Callable[[], None] | None = None,
) -> HookResult:
    """Run the pre hooks ``specs`` in order for ``payload`` and return the verdict.

    ``tick`` (a lease renewal) is called about every ``leases.RENEW_SECONDS`` while a hook runs;
    an exception from it ends the hook's process group and propagates.

    The run ends at the first hook that does not continue (a veto or an escalation is final).
    ``decision_ids`` collects the valid ones of every hook that ran, in order and without
    repeats, up to ``MAX_DECISION_IDS``.
    """
    try:
        _check_env_args(name, object_id, object_type)
    except PayloadInvalid:  # fail closed: the hook does not run and the step is vetoed
        print(f"warning: {HOOK_PAYLOAD_INVALID}", file=sys.stderr)
        return HookResult("veto", "not_started")
    stdin = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    ids: list[str] = []
    warnings: list[str] = []
    verdict: Verdict = "continue"
    cause: Cause = "ok"
    for spec in specs:
        verdict, cause, found, cut = _run_one(
            spec, name=name, object_id=object_id, object_type=object_type, stdin=stdin, tick=tick
        )
        ids.extend(i for i in found if i not in ids)
        if cut and WARNING_CUT not in warnings:
            warnings.append(WARNING_CUT)
        if verdict != "continue":
            break
    return HookResult(verdict, cause, tuple(ids[:MAX_DECISION_IDS]), tuple(warnings))


def run_post(
    specs: Sequence[Mapping[str, Any]],
    *,
    name: str,
    object_id: str,
    object_type: str,
    payload: Mapping[str, Any],
    tick: Callable[[], None] | None = None,
) -> None:
    """Run the post hooks ``specs`` once each, in order, whatever any of them answers.

    ``tick`` is for a caller that holds a lease while the hooks run (``scan``'s): it is called
    about every ``leases.RENEW_SECONDS``; when it raises, the running hook's process group is
    ended and no later hook runs.

    Best effort: an exit status, a timeout, a signal or a shell that cannot start changes nothing
    and ends nothing (a post hook cannot undo what is stored), and so does an unexpected
    ``Exception`` from the runner (the later hooks still run). No lease is held while a post hook
    runs, so there is no tick. A ``BaseException`` (a signal exit) propagates: the caller drops
    it and the remaining hooks do not run. ``async`` is accepted and, in 0.x, changes nothing:
    every hook runs in order and is waited for (bounded by its own timeout), so no hook outlives
    the call, holds a lease or races the stored result.
    """
    try:
        _check_env_args(name, object_id, object_type)
    except PayloadInvalid:  # fail closed: nothing fires
        print(f"warning: {HOOK_PAYLOAD_INVALID}", file=sys.stderr)
        return
    stdin = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    lost = False

    def beat() -> None:
        nonlocal lost
        try:
            if tick is not None:
                tick()
        except BaseException:
            lost = True
            raise

    for spec in specs:
        try:
            _run_one(
                spec,
                name=name,
                object_id=object_id,
                object_type=object_type,
                stdin=stdin,
                tick=None if tick is None else beat,
            )
        except Exception:  # noqa: BLE001  # best effort: nothing a hook does may fail the call
            if lost:
                return  # the caller's lease is gone: no later hook runs
            continue


# --- pre-draft --------------------------------------------------------------------------------


def pre_draft_payload(
    *,
    proposal_id: str,
    labels: Sequence[str],
    retro_id: str,
    candidate_id: str,
    revision: int,
    target_class: str,
    risk: str,
    tier: str,
    model: str | None,
) -> dict[str, Any]:
    """The ``pre-draft`` payload (``schemas/hooks/pre-draft.json``). Ids and closed words only:
    no retro, candidate, model or file text. ``revision`` is the run number about to start."""
    return {
        "tool": "self-improve",
        "hook": "pre-draft",
        "object_type": "proposal",
        "object_id": proposal_id,
        "event_id": new_event_id(),
        "labels": list(labels),
        "reads_third_party": False,
        "tainted": False,
        "retro_id": retro_id,
        "candidate_id": candidate_id,
        "revision": revision,
        "target_class": target_class,
        "risk": risk,
        "tier": tier,
        "model": model,
    }


def run_pre_draft(
    cfg: config.Config,
    row: Proposal,
    *,
    candidate: Mapping[str, Any],
    tier: str,
    model: str | None,
    revision: int,
    tick: Callable[[], None] | None = None,
) -> HookResult:
    """Run ``hooks.pre-draft`` for a proposal that is about to start a model run."""
    specs = configured(cfg, "pre-draft")
    if not specs:
        return HookResult("continue")
    ids = checked_row(row)
    if ids is None:  # fail closed: a corrupt row never reaches a hook and the step is vetoed
        return HookResult("veto", "not_started")
    payload = pre_draft_payload(
        proposal_id=ids.proposal_id,
        labels=ids.labels,
        retro_id=ids.retro_id,
        candidate_id=ids.candidate_id,
        revision=revision,
        target_class=candidate["target_class"],
        risk=candidate["risk"],
        tier=tier,
        model=model,
    )
    return run_pre(
        specs,
        name="pre-draft",
        object_id=row.id,
        object_type="proposal",
        payload=payload,
        tick=tick,
    )


# --- post-attention ---------------------------------------------------------------------------

ATTENTION_STATES = {"ready": "proposal_ready", "failed": "draft_failed"}
"""The states whose entry fires ``post-attention`` for a proposal, with their closed reason."""


def post_attention_payload(
    *,
    proposal_id: str,
    labels: Sequence[str],
    reason: str,
    retro_id: str,
    candidate_id: str,
    failure_reason: str | None,
) -> dict[str, Any]:
    """The ``post-attention`` payload of a proposal (``schemas/hooks/post-attention.json``).
    Ids and closed words only: no retro, candidate, model, rationale or file text."""
    return {
        "tool": "self-improve",
        "hook": "post-attention",
        "object_type": "proposal",
        "object_id": proposal_id,
        "event_id": new_event_id(),
        "labels": list(labels),
        "reads_third_party": False,
        "tainted": False,
        "reason": reason,
        "details": {
            "retro_id": retro_id,
            "candidate_id": candidate_id,
            "failure_reason": failure_reason,
        },
    }


def fire_post_attention(
    cfg: config.Config,
    row: Proposal,
    reason: str,
    tick: Callable[[], None] | None = None,
) -> None:
    """``post-attention`` for a proposal that has just entered ``ready`` or ``failed``.

    Best effort, once per call, never raises: a payload that cannot be built, a state or a stored
    reason that does not match ``reason``, or any failure of a hook changes nothing stored. The
    callers fire it only after a live state entry (never from recovery, never for a revision that
    leaves the state as it was) and hold no proposal lease; ``scan`` holds its own and passes
    ``tick`` to keep it alive while the hook runs. A corrupt row (``row_ids``) fires nothing and
    warns ``hook_payload_invalid``.
    """
    try:
        specs = configured(cfg, "post-attention")
        if not specs or ATTENTION_STATES.get(row.state) != reason:
            return
        failure = row.data["reason"] if reason == "draft_failed" else None
        if reason == "draft_failed" and failure not in STORED_FAILED_REASONS:
            return
        ids = checked_row(row)
        if ids is None:
            return
        payload = post_attention_payload(
            proposal_id=ids.proposal_id,
            labels=ids.labels,
            reason=reason,
            retro_id=ids.retro_id,
            candidate_id=ids.candidate_id,
            failure_reason=failure,
        )
        run_post(
            specs,
            name="post-attention",
            object_id=row.id,
            object_type="proposal",
            payload=payload,
            tick=tick,
        )
    except Exception:  # noqa: BLE001  # best effort
        return


def scan_failing_payload(
    *, scan_id: str, consecutive_failures: int, first_failed_at: str, last_failed_at: str
) -> dict[str, Any]:
    """The ``post-attention`` payload for ``scan_failing`` (``schemas/hooks/post-attention.json``).
    A closed reason, a count and two timestamps: no text."""
    return {
        "tool": "self-improve",
        "hook": "post-attention",
        "object_type": "scan",
        "object_id": scan_id,
        "event_id": new_event_id(),
        "labels": [],
        "reads_third_party": False,
        "tainted": False,
        "reason": "scan_failing",
        "details": {
            "consecutive_failures": consecutive_failures,
            "first_failed_at": first_failed_at,
            "last_failed_at": last_failed_at,
        },
    }


def new_scan_run_id() -> str:
    """``sr-`` plus 8 lowercase base32 characters (the ``scan_failing`` ``object_id``)."""
    import base64

    return "sr-" + base64.b32encode(gateway.random_bytes(16)).decode("ascii").lower()[:8]


def fire_scan_failing(
    cfg: config.Config, *, consecutive_failures: int, first_failed_at: str, last_failed_at: str
) -> None:
    """``post-attention`` for a scan that keeps failing (3 consecutive failures, once per streak).

    Best effort: nothing it does or fails to do changes the scan's result. The caller holds no
    lease.
    """
    try:
        specs = configured(cfg, "post-attention")
        if not specs:
            return
        scan_id = new_scan_run_id()
        payload = scan_failing_payload(
            scan_id=scan_id,
            consecutive_failures=consecutive_failures,
            first_failed_at=first_failed_at,
            last_failed_at=last_failed_at,
        )
        run_post(
            specs, name="post-attention", object_id=scan_id, object_type="scan", payload=payload
        )
    except Exception:  # noqa: BLE001  # best effort
        return
