"""``show``: print one proposal (the review view, or the Proposal object with ``--json``)."""

from __future__ import annotations

import argparse
import sys

from .. import config, idgrammar, proposals, showview, store
from ..errors import CliError
from .base import CONFIG, Command, Invocation


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("proposal_id", metavar="PROPOSAL_ID", type=idgrammar.proposal_id_arg)
    parser.add_argument("--diff", action="store_true", help="add the rendered diff to --json")


def run(inv: Invocation) -> int:
    args = inv.args
    cfg = config.load(strict=False, config_path=getattr(args, "config", None))
    db = store.open_store(read_only=True)
    if db is None:
        raise CliError("not_found", "No such proposal.")
    try:
        p = proposals.get(db.conn, proposals.resolve_ref(db.conn, args.proposal_id))
    finally:
        db.close()
    if p is None:  # removed between the two reads
        raise CliError("not_found", "No such proposal.")
    obj, review, info = showview.build(p, cfg)
    if info is None and obj["replacements"]:
        inv.note("The diff is not shown: the target is not the recorded pre-image.")
    if inv.json:
        obj["warnings"] = showview.merge_warnings(obj["warnings"], cfg)
        if args.diff and info is not None:
            obj["diff"] = showview.diff_string(info)
        inv.emit(obj)
        return 0
    sys.stdout.write(showview.view(review))
    for w in cfg.warnings:
        inv.note(f"warning: {w}")
    return 0


COMMAND = Command(
    name="show",
    help="show one proposal",
    order=50,
    configure=configure,
    run=run,
    flags=frozenset({CONFIG}),
)
