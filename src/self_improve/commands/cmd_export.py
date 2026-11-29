"""``export``: print the audit log as JSON lines."""

from __future__ import annotations

import argparse

from .base import CONFIG, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    # TODO(#41): validate WHEN (an ISO timestamp or a duration such as 7d or 12h).
    parser.add_argument("--since", metavar="WHEN")


COMMAND = Command(
    name="export",
    help="print the audit log as JSON lines",
    order=120,
    configure=configure,
    run=not_implemented(41),  # TODO(#41): export
    flags=frozenset({CONFIG}),
)
