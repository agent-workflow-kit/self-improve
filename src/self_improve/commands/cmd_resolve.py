"""``resolve``: give an unresolved proposal its target and draft it."""

from __future__ import annotations

import argparse

from .. import idgrammar
from ..errors import usage
from .base import STATE_CHANGING, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    parser.add_argument(
        "--target", required=True, metavar="PATH", type=idgrammar.path_arg("--target")
    )
    parser.add_argument(
        "--context-file",
        action="append",
        default=[],
        metavar="PATH",
        type=idgrammar.path_arg("--context-file"),
    )


def check(args: argparse.Namespace) -> None:
    if len(args.context_file) > 4:
        raise usage("--context-file", "At most 4 --context-file flags.")


COMMAND = Command(
    name="resolve",
    help="give an unresolved proposal its target",
    order=20,
    configure=configure,
    run=not_implemented(29),  # TODO(#29): resolve
    flags=STATE_CHANGING,
    check=check,
)
