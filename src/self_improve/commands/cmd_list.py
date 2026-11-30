"""``list``: read-only listing of proposals."""

from __future__ import annotations

import argparse

from .. import config, gateway, idgrammar, listing, render, store
from .base import CONFIG, Command, Invocation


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


def run(inv: Invocation) -> int:
    args = inv.args
    cfg = config.load(strict=False, config_path=getattr(args, "config", None))
    warnings = list(cfg.warnings)
    now = gateway.now()
    rows: list[dict[str, object]] = []
    truncated = False
    db = store.open_store(read_only=True)
    if db is not None:
        try:
            rows, truncated = listing.select(  # type: ignore[assignment]
                db.conn,
                states=args.state,
                retro=args.retro,
                target=args.target,
                labels=args.label,
                attention=args.attention,
                limit=args.limit,
                now=now,
            )
        finally:
            db.close()
    if inv.json:
        inv.emit({"proposals": rows, "truncated": truncated, "warnings": warnings})
        return 0
    for row in rows:
        inv.say(
            " ".join(
                [
                    str(row["id"]),
                    str(row["state"]),
                    render.escape_line(str(row["target_path"])) if row["target_path"] else "-",
                    str(row["updated_at"]),
                ]
            )
        )
    if truncated:
        inv.note("more proposals match than --limit shows")
    for w in warnings:
        inv.note(f"warning: {w}")
    return 0


COMMAND = Command(
    name="list",
    help="list proposals",
    order=40,
    configure=configure,
    run=run,
    flags=frozenset({CONFIG}),
)
