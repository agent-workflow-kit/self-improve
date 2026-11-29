"""``validate``: offline checks; ``--probe`` adds live ones."""

from __future__ import annotations

import argparse

from .base import CONFIG, Command, not_implemented


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("--probe", action="store_true", help="add live checks")


COMMAND = Command(
    name="validate",
    help="check the config, state directory and dependencies",
    order=110,
    configure=configure,
    run=not_implemented(8),  # TODO(#8): offline validate; TODO(#41): --probe
    flags=frozenset({CONFIG}),
    # --config is accepted without --probe only.
    config_allowed=lambda args: not args.probe,
)
