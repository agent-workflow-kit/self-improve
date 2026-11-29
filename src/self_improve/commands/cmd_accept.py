"""``accept``: confirm a plan hash and write the target."""

from __future__ import annotations

import argparse

from .. import idgrammar
from ..errors import usage
from .base import STATE_CHANGING, YES, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    parser.add_argument("--expect-plan", metavar="HASH", type=idgrammar.expect_plan_arg)
    parser.add_argument("--allow-sensitive", action="store_true")


def check(args: argparse.Namespace) -> None:
    if getattr(args, "yes", False) and args.expect_plan is None:
        raise usage("--expect-plan", "--yes needs --expect-plan.")
    # TODO(#33): --yes with an auto: actor (20 actor_not_human) and --yes with --allow-sensitive
    # (20 sensitive_not_allowed) are refusals at Accept order step 1, decided with the actor.


COMMAND = Command(
    name="accept",
    help="apply a proposal after a human confirmation",
    order=70,
    configure=configure,
    run=not_implemented(33),  # TODO(#33): accept
    flags=STATE_CHANGING | {YES},
    check=check,
)
