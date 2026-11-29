"""``prune``: apply the retention rules."""

from __future__ import annotations

import argparse

from .base import STATE_CHANGING, Command, not_implemented


def configure(_parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    return None


COMMAND = Command(
    name="prune",
    help="remove expired proposals, backups and sessions",
    order=100,
    configure=configure,
    run=not_implemented(22),  # TODO(#22): prune
    flags=STATE_CHANGING,
)
