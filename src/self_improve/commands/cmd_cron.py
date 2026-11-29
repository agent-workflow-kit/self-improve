"""``cron install|uninstall``: the managed crontab block."""

from __future__ import annotations

import argparse

from .. import idgrammar
from .base import DRY_RUN, Command, not_implemented


def configure(parser: argparse.ArgumentParser, common: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="cron_action", metavar="<action>", required=True)
    install = actions.add_parser("install", parents=[common], help="install the managed block")
    install.add_argument("--scan-every", metavar="INTERVAL", type=idgrammar.scan_every_arg)
    install.add_argument("--env-file", metavar="PATH", type=idgrammar.env_file_arg)
    actions.add_parser("uninstall", parents=[common], help="remove the managed block")


COMMAND = Command(
    name="cron",
    help="install or remove the managed crontab block",
    order=130,
    configure=configure,
    run=not_implemented(39),  # TODO(#39): cron install and uninstall
    flags=frozenset({DRY_RUN}),
)
