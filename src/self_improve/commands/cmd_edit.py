"""``edit``: revise a proposal by resuming its drafting session."""

from __future__ import annotations

import argparse

from .. import idgrammar
from .base import STATE_CHANGING, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    # Instructions are never an argument: a file path, or - for standard input.
    parser.add_argument(
        "--prompt-file", required=True, metavar="PATH|-", type=idgrammar.prompt_file_arg
    )


COMMAND = Command(
    name="edit",
    help="revise a proposal with an instruction",
    order=60,
    configure=configure,
    run=not_implemented(31),  # TODO(#31): edit
    flags=STATE_CHANGING,
)
