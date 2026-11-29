"""The command registry.

Every command already has its module ``cmd_<name>.py`` exporting one ``COMMAND``, and is listed
here once, so an issue that implements a command edits only its own module and never this file.
Adding a new command (not planned) is one import and one list entry.
"""

from __future__ import annotations

from . import (
    cmd_accept,
    cmd_cron,
    cmd_edit,
    cmd_export,
    cmd_list,
    cmd_propose,
    cmd_prune,
    cmd_reject,
    cmd_resolve,
    cmd_scan,
    cmd_show,
    cmd_undo,
    cmd_validate,
)
from .base import Command

_ALL = (
    cmd_propose.COMMAND,
    cmd_resolve.COMMAND,
    cmd_scan.COMMAND,
    cmd_list.COMMAND,
    cmd_show.COMMAND,
    cmd_edit.COMMAND,
    cmd_accept.COMMAND,
    cmd_reject.COMMAND,
    cmd_undo.COMMAND,
    cmd_prune.COMMAND,
    cmd_validate.COMMAND,
    cmd_export.COMMAND,
    cmd_cron.COMMAND,
)


def discover() -> list[Command]:
    """All commands, in interface order."""
    return sorted(_ALL, key=lambda c: (c.order, c.name))
