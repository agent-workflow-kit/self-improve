"""``propose``: draft proposals for one retro's candidates."""

from __future__ import annotations

import argparse
from typing import Any

from .. import idgrammar
from ..errors import CliError, usage
from .base import STATE_CHANGING, Command, not_implemented

MAX_CONTEXT_FILES = 4


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("retro_id", metavar="RETRO_ID", type=idgrammar.retro_id_arg)
    parser.add_argument(
        "--candidate", action="append", default=[], metavar="cN", type=idgrammar.candidate_arg
    )
    parser.add_argument("--all", action="store_true", help="draft every candidate")
    parser.add_argument("--target", metavar="PATH", type=idgrammar.path_arg("--target"))
    parser.add_argument(
        "--context-file",
        action="append",
        default=[],
        metavar="PATH",
        type=idgrammar.path_arg("--context-file"),
    )
    parser.add_argument("--again", action="store_true")
    parser.add_argument("--skill", metavar="NAME", type=idgrammar.skill_arg)
    parser.add_argument("--mode", default="headless", type=idgrammar.mode_arg)
    parser.add_argument("--model", metavar="M", type=idgrammar.model_arg)
    parser.add_argument(
        "--label", action="append", default=[], metavar="K=V", type=idgrammar.label_arg
    )
    parser.add_argument("--allow-superseded", action="store_true")


def check(args: argparse.Namespace) -> None:
    if args.all == bool(args.candidate):
        raise usage("--candidate", "Give exactly one of --candidate and --all.")
    if len(set(args.candidate)) != len(args.candidate):
        raise usage("--candidate", "A candidate was given twice.")
    if args.target is not None and (args.all or len(args.candidate) != 1):
        raise usage("--target", "--target needs exactly one --candidate.")
    if len(args.context_file) > MAX_CONTEXT_FILES:
        raise usage("--context-file", "At most 4 --context-file flags.")


def error_document(error: CliError) -> dict[str, Any]:
    """``propose --json`` prints its result object even on a non-zero exit."""
    return {"proposals": [], "skipped": [], "warnings": [], "error": error.body()}


COMMAND = Command(
    name="propose",
    help="draft proposals for a retro's candidates",
    order=10,
    configure=configure,
    # TODO(#20): the order of checks up to the model step; TODO(#29): pre-draft hook, limits.
    run=not_implemented(20),
    flags=STATE_CHANGING,
    check=check,
    error_document=error_document,
)
