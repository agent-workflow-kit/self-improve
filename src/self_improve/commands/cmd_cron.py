"""``cron install|uninstall``: the managed crontab block (see ``cronblock``)."""

from __future__ import annotations

import argparse
import os

from .. import config, cronblock, envfile, gateway, idgrammar
from .base import DRY_RUN, Command, Invocation


def configure(parser: argparse.ArgumentParser, common: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="cron_action", metavar="<action>", required=True)
    install = actions.add_parser("install", parents=[common], help="install the managed block")
    install.add_argument("--scan-every", metavar="INTERVAL", type=idgrammar.scan_every_arg)
    install.add_argument("--env-file", metavar="PATH", type=idgrammar.env_file_arg)
    actions.add_parser("uninstall", parents=[common], help="remove the managed block")


def _report(inv: Invocation, verb: str, action: str, block: str) -> None:
    if inv.json:
        inv.emit({"action": action, "block": block})
    elif not inv.quiet:
        inv.say(f"cron {verb}: {action}" + (" (dry run)" if inv.dry_run else ""))
        if inv.dry_run and block:
            inv.say(block.rstrip("\n"))


def install(inv: Invocation) -> int:
    args = inv.args
    config.load(strict=True)  # exit 20 config_unsafe before anything else
    if args.env_file is not None:
        envfile.check(args.env_file)
    block = cronblock.build_block(
        user=gateway.user_name(),
        home=gateway.home_dir(),
        path_env=os.environ.get("PATH", ""),
        scan_every=args.scan_every,
        env_file=args.env_file,
    )

    def compute(data: bytes) -> tuple[bytes, str, str]:
        new, action = cronblock.install_into(data, block)
        return new, action, block

    action, shown = cronblock.edit(compute, dry_run=inv.dry_run)
    _report(inv, "install", action, shown)
    return 0


def uninstall(inv: Invocation) -> int:
    def compute(data: bytes) -> tuple[bytes, str, str]:
        new, action, removed = cronblock.remove_from(data)
        return new, action, cronblock.display(removed)

    action, shown = cronblock.edit(compute, dry_run=inv.dry_run)
    _report(inv, "uninstall", action, shown)
    return 0


def run(inv: Invocation) -> int:
    # TODO(#8): `validate` checks the crontab block state (`crontab`), the env file read from
    # the block (`envfile.problem`, warning `env_file_unsafe`) and `scan_line_without_enable`.
    return install(inv) if inv.args.cron_action == "install" else uninstall(inv)


COMMAND = Command(
    name="cron",
    help="install or remove the managed crontab block",
    order=130,
    configure=configure,
    run=run,
    flags=frozenset({DRY_RUN}),
)
