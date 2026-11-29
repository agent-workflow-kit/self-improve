"""Command-line entry point for self-improve.

This module owns parsing, flag placement, error reporting and exit codes. It does not know any
command: commands register themselves by living in ``commands/cmd_<name>.py`` (see
``commands/__init__.py``).
"""

from __future__ import annotations

import argparse
import functools
import importlib.metadata
import re
import sys
import traceback
from typing import Any, NoReturn

from . import actor as actor_module
from . import idgrammar, sigexit
from .commands import discover
from .commands.base import GATED_FLAGS, STATE_CHANGING, Command, Invocation
from .errors import EXIT_USAGE, CliError

PROG = "self-improve"
DESCRIPTION = (
    "Turn audit findings into proposed edits to skills, CLAUDE.md files or config, "
    "presented for acceptance."
)
USAGE_ERROR = EXIT_USAGE
SILENT_NOTHING_TO_DO = frozenset({"scan_disabled", "no_new_candidates"})
"""Exit-22 reasons that ``--quiet`` silences."""

_FIELD_FLAG = re.compile(r"--[a-z][a-z0-9-]{0,63}")
_FIELD_POSITIONAL = re.compile(r"\b[A-Z][A-Z0-9_]{0,63}\b")


class _ArgumentError(Exception):
    """argparse rejected the command line (its own message stays on standard error)."""


class _Parser(argparse.ArgumentParser):
    """An argparse parser that raises instead of printing usage and exiting 2."""

    def error(self, message: str) -> NoReturn:
        raise _ArgumentError(message)


def _common_flags() -> _Parser:
    """Flags every subcommand line may carry after the command name.

    Defaults are suppressed so a value given before the command name is not overwritten. The
    gated flags exist on every parser and are refused afterwards by ``check_flag_placement`` with
    the documented ``field``, instead of argparse's generic "unrecognized arguments".
    """
    common = _Parser(add_help=False, allow_abbrev=False)
    sup = argparse.SUPPRESS
    common.add_argument("--json", action="store_true", default=sup)
    common.add_argument("--verbose", action="store_true", default=sup)
    common.add_argument("--quiet", action="store_true", default=sup)
    common.add_argument("--dry-run", action="store_true", default=sup)
    common.add_argument("--yes", action="store_true", default=sup)
    common.add_argument("--actor", default=sup, metavar="ACTOR", type=idgrammar.actor_arg)
    common.add_argument(
        "--decision-id",
        action="append",
        default=sup,
        metavar="ID",
        type=idgrammar.decision_id_arg,
    )
    common.add_argument(
        "--config", default=sup, metavar="PATH", type=idgrammar.path_arg("--config")
    )
    return common


@functools.cache
def _commands() -> dict[str, Command]:
    return {c.name: c for c in discover()}


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description=DESCRIPTION, allow_abbrev=False)
    parser.add_argument(
        "--version", action="version", version=f"{PROG} {importlib.metadata.version(PROG)}"
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
    parser.add_argument("--verbose", action="store_true", help="more detail on standard error")
    parser.add_argument("--quiet", action="store_true", help="silence progress and silent exits")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    common = _common_flags()
    for command in _commands().values():
        child = sub.add_parser(
            command.name, parents=[common], help=command.help, allow_abbrev=False
        )
        command.configure(child, common)
    return parser


def check_flag_placement(command: Command, args: argparse.Namespace) -> None:
    """A gated flag on a command that does not take it is exit 2 with ``field`` naming it."""
    for key, flag in GATED_FLAGS.items():
        if not hasattr(args, key):
            continue
        if key not in command.flags:
            raise CliError("usage", f"{flag} is not accepted by {command.name}.", field=flag)
        if key == "config" and command.config_allowed and not command.config_allowed(args):
            raise CliError("usage", f"{flag} is not accepted here.", field=flag)


def _invocation(command: Command, args: argparse.Namespace) -> Invocation:
    check_flag_placement(command, args)
    if command.check is not None:
        command.check(args)
    state_changing = bool(command.flags & STATE_CHANGING)
    return Invocation(
        args=args,
        json=bool(args.json),
        verbose=bool(args.verbose),
        quiet=bool(args.quiet),
        dry_run=bool(getattr(args, "dry_run", False)),
        actor=actor_module.derive(getattr(args, "actor", None)) if state_changing else None,
        decision_ids=list(getattr(args, "decision_id", [])),
    )


def _field_of(message: str) -> str:
    flag = _FIELD_FLAG.search(message)
    if flag:
        return flag.group()
    if "required" in message:
        positional = _FIELD_POSITIONAL.search(message)
        if positional:
            return positional.group()
    return "command" if "invalid choice" in message else "arguments"


def _printable(text: str) -> str:
    return "".join(c if c.isascii() and c.isprintable() else "?" for c in text)[:300]


def _first_command(argv: list[str]) -> str | None:
    known = _commands()
    return next((a for a in argv if a in known), None)


def _report(
    error: CliError, *, json_output: bool, quiet: bool, command: Command | None, extra: str = ""
) -> int:
    """Text on standard error always (but not a silenced exit 22); the envelope on stdout with
    ``--json``. ``propose`` prints its result object instead of the plain envelope.
    """
    silent = quiet and error.details.get("reason") in SILENT_NOTHING_TO_DO
    if not silent:
        print(f"{PROG}: error: {error.text()}", file=sys.stderr)
        if extra:
            print(f"{PROG}: {extra}", file=sys.stderr)
    if json_output:
        document: dict[str, Any]
        if command is not None and command.error_document is not None:
            document = command.error_document(error)
        else:
            document = error.envelope()
        Invocation(args=argparse.Namespace()).emit(document)
    return error.exit_code


def main(argv: list[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    json_requested = "--json" in args_in
    quiet_requested = "--quiet" in args_in
    command: Command | None = None
    with sigexit.installed():
        try:
            parser = build_parser()
            # Before parsing, guess the command from the arguments, so a grammar error raised
            # while parsing still prints that command's error document (propose's result object).
            guess = _first_command(args_in)
            command = _commands()[guess] if guess else None
            try:
                args = parser.parse_args(args_in)
            except _ArgumentError as exc:
                name = _first_command(args_in)
                error = CliError("usage", "Invalid command line.", field=_field_of(str(exc)))
                return _report(
                    error,
                    json_output=json_requested,
                    quiet=quiet_requested,
                    command=_commands().get(name) if name else None,
                    extra=_printable(str(exc)),
                )
            name = args.command
            if name is None:
                parser.print_help(sys.stderr)
                return USAGE_ERROR
            command = _commands()[name]
            invocation = _invocation(command, args)
            return command.run(invocation)
        except CliError as error:
            return _report(
                error, json_output=json_requested, quiet=quiet_requested, command=command
            )
        except sigexit.SignalExit as stop:
            return stop.code
        except KeyboardInterrupt:
            return sigexit.exit_code(2)
        except Exception:
            # Never show the exception text (it may carry file or model text); --verbose shows
            # the traceback on standard error for the person debugging.
            if "--verbose" in args_in:
                traceback.print_exc()
            return _report(
                CliError("internal"),
                json_output=json_requested,
                quiet=quiet_requested,
                command=command,
            )
