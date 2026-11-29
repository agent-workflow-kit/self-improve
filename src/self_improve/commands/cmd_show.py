"""``show``: print one proposal."""

from __future__ import annotations

import argparse

from .. import idgrammar
from .base import CONFIG, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    parser.add_argument("--diff", action="store_true", help="add the rendered diff to --json")


COMMAND = Command(
    name="show",
    help="show one proposal",
    order=50,
    configure=configure,
    run=not_implemented(21),  # TODO(#21): show
    flags=frozenset({CONFIG}),
)
