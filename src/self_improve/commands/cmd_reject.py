"""``reject``: close a proposal."""

from __future__ import annotations

import argparse

from .. import idgrammar
from .base import STATE_CHANGING, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)


COMMAND = Command(
    name="reject",
    help="reject a proposal",
    order=80,
    configure=configure,
    run=not_implemented(22),  # TODO(#22): reject
    flags=STATE_CHANGING,
)
