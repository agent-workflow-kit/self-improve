"""``accept``: confirm a plan hash and write the target."""

from __future__ import annotations

import argparse

from .. import applyflow, idgrammar
from ..errors import CliError, usage
from .base import STATE_CHANGING, YES, Command, Invocation


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    parser.add_argument("--expect-plan", metavar="HASH", type=idgrammar.expect_plan_arg)
    parser.add_argument("--allow-sensitive", action="store_true")


def check(args: argparse.Namespace) -> None:
    if getattr(args, "yes", False) and args.expect_plan is None:
        raise usage("--expect-plan", "--yes needs --expect-plan.")
    # --yes with an auto: actor and --yes with --allow-sensitive are refusals at Accept order
    # step 1; they need the actor, so applyflow.run decides them.


def execute(_confirmed: applyflow.ConfirmedPlan, _inv: Invocation) -> int:
    """TODO(#34): the write sequence for accept (docs/interface.md, Accept order step 13 on).

    ``_confirmed`` is the hand-off: the confirmed plan, the target identity to reopen, the bytes
    to replace and to write, the held lease and state directory (the target lock is held by the
    caller too), the actor and the decision ids. Until then nothing is written.
    """
    raise CliError("internal", "The write sequence of accept is not implemented yet (issue #34).")


def run(inv: Invocation) -> int:
    return applyflow.run(inv, "accept", execute)


COMMAND = Command(
    name="accept",
    help="apply a proposal after a human confirmation",
    order=70,
    configure=configure,
    run=run,
    flags=STATE_CHANGING | {YES},
    check=check,
)
