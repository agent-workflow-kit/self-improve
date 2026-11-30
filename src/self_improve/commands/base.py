"""The types every command module uses.

To implement a command, edit only its own ``cmd_<name>.py``: it exports one ``COMMAND``, listed
once in ``commands/__init__.py``. ``cli.py`` never names a command.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..actor import Actor
from ..errors import CliError

# Flags that exist only on some commands. Each command lists the ones it takes in ``flags``;
# giving any other one is a usage error naming the flag (``cli.check_flag_placement``).
DRY_RUN = "dry_run"
YES = "yes"
ACTOR = "actor"
DECISION_ID = "decision_id"
CONFIG = "config"
GATED_FLAGS: dict[str, str] = {
    DRY_RUN: "--dry-run",
    YES: "--yes",
    ACTOR: "--actor",
    DECISION_ID: "--decision-id",
    CONFIG: "--config",
}
STATE_CHANGING = frozenset({DRY_RUN, ACTOR, DECISION_ID})
"""``propose``, ``resolve``, ``scan``, ``edit``, ``accept``, ``reject``, ``undo``, ``prune``."""


@dataclass
class Invocation:
    """What a handler gets: the parsed arguments plus the resolved global state."""

    args: argparse.Namespace
    json: bool = False
    verbose: bool = False
    quiet: bool = False
    dry_run: bool = False
    actor: Actor | None = None
    decision_ids: list[str] = field(default_factory=list)

    def emit(self, document: Any) -> None:
        """Print a ``--json`` document: one ASCII line with sorted keys."""
        print(json.dumps(document, ensure_ascii=True, sort_keys=True), file=sys.stdout)

    def say(self, text: str) -> None:
        """Print result text on standard output."""
        print(text, file=sys.stdout)

    def warn(self, text: str) -> None:
        """A warning on standard error that ``--quiet`` does not silence (for the errors whose
        envelope has no ``warnings`` slot, e.g. ``recovery_pending`` of a dry run)."""
        print(text, file=sys.stderr)

    def note(self, text: str) -> None:
        """Print progress or diagnostics on standard error (silenced by ``--quiet``)."""
        if not self.quiet:
            print(text, file=sys.stderr)


Handler = Callable[[Invocation], int]


@dataclass(frozen=True)
class Command:
    name: str
    help: str
    order: int
    """Position in ``--help`` (the interface's command order)."""
    configure: Callable[[argparse.ArgumentParser, argparse.ArgumentParser], None]
    """``configure(parser, common)``: add arguments; use ``parents=[common]`` for nested parsers."""
    run: Handler
    flags: frozenset[str] = frozenset()
    """Gated flags this command takes (names from ``GATED_FLAGS``)."""
    config_allowed: Callable[[argparse.Namespace], bool] | None = None
    """For ``--config``: a predicate on the parsed arguments (``validate`` refuses it with
    ``--probe``). ``None`` means allowed whenever ``config`` is in ``flags``."""
    check: Callable[[argparse.Namespace], None] | None = None
    """Cross-flag checks, run after parsing; raise a usage ``CliError``."""
    error_document: Callable[[CliError], dict[str, Any]] | None = None
    """When set, ``--json`` failures print this document instead of the plain envelope
    (``propose`` only: its stdout is always its result object)."""


def not_implemented(issue: int) -> Handler:
    """A handler for a command whose stage has not landed (exit 1 ``internal``)."""

    def run(_inv: Invocation) -> int:
        raise CliError("internal", f"This command is not implemented yet (issue #{issue}).")

    return run
