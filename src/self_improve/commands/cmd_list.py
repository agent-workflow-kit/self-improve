"""``list``: read-only listing of proposals."""

from __future__ import annotations

import argparse

from .. import idgrammar
from .base import CONFIG, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state", action="append", default=[], metavar="S", type=idgrammar.state_arg
    )
    parser.add_argument("--retro", metavar="ID", type=idgrammar.retro_filter_arg)
    parser.add_argument("--target", metavar="PATH", type=idgrammar.path_arg("--target"))
    parser.add_argument(
        "--label", action="append", default=[], metavar="K=V", type=idgrammar.label_arg
    )
    parser.add_argument("--attention", action="store_true")
    parser.add_argument(
        "--limit", default=100, metavar="N", type=idgrammar.int_range_arg("--limit", 1, 1000)
    )


COMMAND = Command(
    name="list",
    help="list proposals",
    order=40,
    configure=configure,
    run=not_implemented(21),  # TODO(#21): list
    flags=frozenset({CONFIG}),
)
