"""``scan``: cron-safe batch drafting."""

from __future__ import annotations

import argparse

from .. import idgrammar
from .base import STATE_CHANGING, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", metavar="N", type=idgrammar.int_range_arg("--limit", 1, 100))


COMMAND = Command(
    name="scan",
    help="draft proposals for new candidates in batch (opt-in)",
    order=30,
    configure=configure,
    run=not_implemented(37),  # TODO(#37): the scan loop
    flags=STATE_CHANGING,
)
