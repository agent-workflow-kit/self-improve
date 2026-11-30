"""``reject``: close a proposal (reason ``user``)."""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime

from .. import config, gateway, idgrammar, leases, proposals, retention, store
from ..errors import CliError
from ..proposals import Proposal
from .base import STATE_CHANGING, Command, Invocation


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)


def _check_state(p: Proposal) -> None:
    if p.state == "rejected":
        raise CliError("not_found.already_in_state", state="rejected")
    if p.state not in proposals.EVENTS["reject"].sources:
        raise CliError(
            "refused.not_ready", state=p.state, expected=list(proposals.EVENTS["reject"].sources)
        )


def _load(conn: sqlite3.Connection, ref: str) -> Proposal:
    found = proposals.get(conn, proposals.resolve_ref(conn, ref))
    if found is None:
        raise CliError("not_found")
    return found


def _check_free(conn: sqlite3.Connection, p: Proposal, now: datetime) -> None:
    """The dry-run twin of the compare-and-set's lease and ``applies`` conditions."""
    # TODO(#26): recovery_pending warning on the already_running error of a dry run (the error
    # envelope carries no warnings today; docs/interface.md Apply recovery requires it for an
    # ``applies`` row).
    busy = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM applies WHERE proposal_id = ?)", (p.id,)
    ).fetchone()[0]
    if busy or leases.is_live_in(conn, p.id, now):
        raise CliError("refused.already_running")


def run(inv: Invocation) -> int:
    retention.check_decision_ids(inv.decision_ids)  # exit 2 wins over an unsafe config (exit 20)
    config.load(strict=True)
    ref: str = inv.args.proposal_id
    # TODO(#34, #26, #32): apply and lease recovery runs here first (never under --dry-run).
    if inv.dry_run:
        db = store.open_store(read_only=True)
        if db is None:
            raise CliError("not_found")
        with db, db.read() as conn:
            p = _load(conn, ref)
            _check_state(p)
            _check_free(conn, p, gateway.now())
        document = {"dry_run": True, "proposal_id": p.id, "state": p.state, "to": "rejected"}
        if inv.json:
            inv.emit(document)
        else:
            inv.say(f"would reject {p.id} ({p.state})")
        return 0
    with store.open_store() as db:
        with db.write() as tx:
            current = _load(tx, ref)
            _check_state(current)
            proposals.transition(tx, current.id, "reject", reason="user")
            after = proposals.get(tx, current.id)
            assert after is not None
            # Built inside the transaction: a stored row the output cannot show rolls back.
            document = proposals.to_object(after)
        # TODO(#28): forget the draft session (claude-session forget --purge); retried by prune.
        # TODO(#40): the post-attention hook for the new state.
        if not retention.log_entered(after, inv.actor, inv.decision_ids):
            inv.note("warning: the log record could not be written")
    if inv.json:
        inv.emit(document)
    else:
        inv.say(f"rejected {after.id}")
    return 0


COMMAND = Command(
    name="reject",
    help="reject a proposal",
    order=80,
    configure=configure,
    run=run,
    flags=STATE_CHANGING,
)
