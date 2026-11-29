"""Command-line entry point for self-improve."""

from __future__ import annotations

import argparse
import importlib.metadata
import sys

PROG = "self-improve"
DESCRIPTION = (
    "Turn audit findings into proposed edits to skills, CLAUDE.md files or config, "
    "presented for acceptance."
)
USAGE_ERROR = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=DESCRIPTION,
    )
    parser.add_argument(
        "--version", action="version", version=f"{PROG} {importlib.metadata.version(PROG)}"
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
    parser.add_subparsers(dest="command", metavar="<command>")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command: str | None = args.command
    if command is None:
        parser.print_help(sys.stderr)
        return USAGE_ERROR
    return 0
