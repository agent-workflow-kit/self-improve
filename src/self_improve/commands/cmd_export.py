"""``export``: print the audit log as JSON lines (``auditexport`` selects and checks them)."""

from __future__ import annotations

import argparse
import sys

from .. import auditexport, config, gateway
from .base import CONFIG, Command, Invocation


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("--since", metavar="WHEN", type=auditexport.since_arg)


def run(inv: Invocation) -> int:
    cfg = config.load(strict=False, config_path=getattr(inv.args, "config", None))
    exported = auditexport.read(inv.args.since, gateway.now())
    out = sys.stdout.buffer
    try:
        out.write(b"".join(line + b"\n" for line in exported.lines))
        out.flush()
    except BrokenPipeError:
        # The reader went away: drop what is unwritten, so the final flush cannot fail again.
        gateway.point_at_devnull(out.fileno())
        return 0
    for warning in cfg.warnings:
        inv.note(f"warning: {warning}")
    if exported.skipped:
        inv.note(f"warning: {exported.skipped} lines of the audit log are not records (skipped)")
    return 0


COMMAND = Command(
    name="export",
    help="print the audit log as JSON lines",
    order=120,
    configure=configure,
    run=run,
    flags=frozenset({CONFIG}),
)
