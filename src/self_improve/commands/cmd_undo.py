"""``undo``: confirm a plan hash and write the target."""

from __future__ import annotations

import argparse

from .. import apply, applyflow, idgrammar
from ..errors import usage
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


def execute(confirmed: applyflow.ConfirmedPlan, inv: Invocation) -> int:
    """The write sequence for undo (docs/interface.md, Accept order step 13 on): ``apply``."""
    return apply.execute(confirmed, inv)


def run(inv: Invocation) -> int:
    return applyflow.run(inv, "undo", execute)


COMMAND = Command(
    name="undo",
    help="restore the pre-image of an applied proposal",
    order=90,
    configure=configure,
    run=run,
    flags=STATE_CHANGING | {YES},
    check=check,
)
