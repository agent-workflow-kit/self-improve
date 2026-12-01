"""The ``pre-accept`` and ``post-accept`` hooks of ``accept`` and ``undo`` (docs/interface.md,
Hooks and Accept order step 13 and 15).

The payloads carry ids, the path, closed words and hashes only: no proposal, edit, retro or file
text (``schemas/hooks/pre-accept.json``, ``post-accept.json``). The runner is ``hooks.py``'s;
``apply.py`` calls these functions and never fires them from recovery.

``pre-accept`` runs after the confirmation, with the proposal's lease and the target lock held,
before the intent row, the audit record and the write: a veto or an escalation raises the
``CliError`` of the verdict and nothing was written. ``post-accept`` runs after the outcome
record, the state change and the release of the lock and the lease, once, and nothing it does
is looked at.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from . import hooks
from .errors import CliError

if TYPE_CHECKING:
    from .applyflow import ConfirmedPlan

VERDICT_ERRORS = {"veto": "vetoed.hook_vetoed", "escalate": "needs_human.hook_escalated"}


def _common(name: str, proposal_id: str, labels: Sequence[str]) -> dict[str, Any]:
    return {
        "tool": "self-improve",
        "hook": name,
        "object_type": "proposal",
        "object_id": proposal_id,
        "event_id": hooks.new_event_id(),
        "labels": list(labels),
        "reads_third_party": False,
        "tainted": False,
        "proposal_id": proposal_id,
    }


def pre_accept_payload(
    *,
    proposal_id: str,
    labels: Sequence[str],
    action: str,
    target_path: str,
    tier: str,
    plan_sha256: str,
) -> dict[str, Any]:
    """The ``pre-accept`` payload; ``plan_sha256`` is the confirmed plan, never re-derived."""
    return _common("pre-accept", proposal_id, labels) | {
        "action": action,
        "target_path": target_path,
        "tier": tier,
        "plan_sha256": plan_sha256,
    }


def post_accept_payload(
    *,
    proposal_id: str,
    labels: Sequence[str],
    action: str,
    result: str,
    pre_sha256: str,
    post_sha256: str | None,
    tier: str,
) -> dict[str, Any]:
    """The ``post-accept`` payload; ``post_sha256`` is null unless the write completed."""
    return _common("post-accept", proposal_id, labels) | {
        "action": action,
        "result": result,
        "pre_sha256": pre_sha256,
        "post_sha256": post_sha256,
        "tier": tier,
    }


def run_pre_accept(c: ConfirmedPlan, tick: Callable[[], None]) -> tuple[str, ...]:
    """Run ``hooks.pre-accept``; returns the hooks' ``decision_id`` values. Raises the veto
    (exit 11) or the hold (exit 13) as a ``CliError`` (``tick`` renews the lease)."""
    specs = hooks.configured(c.cfg, "pre-accept")
    if not specs:
        return ()
    d = c.derived
    ids = hooks.checked_row(d.proposal)
    if ids is None:  # fail closed: a corrupt row never reaches a hook; the step is vetoed
        raise CliError(VERDICT_ERRORS["veto"])
    payload = pre_accept_payload(
        proposal_id=ids.proposal_id,
        labels=ids.labels,
        action=d.action,
        target_path=d.plan.path,
        tier=d.tier,
        plan_sha256=d.plan_sha256,
    )
    found = hooks.run_pre(
        specs,
        name="pre-accept",
        object_id=d.proposal.id,
        object_type="proposal",
        payload=payload,
        tick=tick,
    )
    if found.verdict != "continue":
        raise CliError(VERDICT_ERRORS[found.verdict])
    return found.decision_ids


def run_post_accept(c: ConfirmedPlan, result: str, post_sha256: str | None) -> None:
    """Run ``hooks.post-accept`` for a write that ended live (never for a recovered one). The
    caller has released the lease and the target lock, so there is nothing to renew."""
    specs = hooks.configured(c.cfg, "post-accept")
    if not specs:
        return
    d = c.derived
    ids = hooks.checked_row(d.proposal)
    if ids is None:  # fail closed: nothing fires
        return
    payload = post_accept_payload(
        proposal_id=ids.proposal_id,
        labels=ids.labels,
        action=d.action,
        result=result,
        pre_sha256=d.identity.sha256,
        post_sha256=post_sha256,
        tier=d.tier,
    )
    hooks.run_post(
        specs,
        name="post-accept",
        object_id=d.proposal.id,
        object_type="proposal",
        payload=payload,
    )
