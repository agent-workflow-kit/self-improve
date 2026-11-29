"""The ``--env-file`` of ``cron install``: the file cron sources before each command.

Cron runs it as the user, so anyone who can write it or replace it runs code as the user. The
file is checked on one open descriptor (no symlink, regular, owned by the user, not group- or
other-writable, at most 64 KiB) and the directories above it get the config directory-chain
check. Its content is not inspected: what it holds is the user's own code, so the checks guard
who can change it, not what it says. Nothing in the file is ever put in a message: a failure is
a fixed reason token.
"""

from __future__ import annotations

import errno
from pathlib import Path

from . import config, gateway, targets
from .errors import CliError

MAX_BYTES = 64 * 1024
FIELD = "--env-file"

MESSAGES = {
    "bad_path": "The env file path is not a clean absolute path.",
    "unsafe_directory": "A directory above the env file is unsafe.",
    "missing": "The env file does not exist.",
    "symlink": "The env file is a symlink.",
    "unreadable": "The env file cannot be read.",
    "not_regular": "The env file is not a regular file.",
    "foreign_owner": "The env file is not owned by you.",
    "group_writable": "The env file is group-writable.",
    "other_writable": "The env file is other-writable.",
    "too_large": "The env file is over 64 KiB.",
}


def lexical_ok(path: str) -> bool:
    """Absolute and lexically normal (``targets.path_error``: no empty, ``.`` or ``..`` segment,
    no trailing slash, no control, format or surrogate character) and free of ``%``."""
    return path.startswith("/") and "%" not in path and targets.path_error(path) is None


def _directory_problem(path: Path) -> bool:
    return bool(config.check_dir_chain(path, Path(gateway.home_dir())))


def problem(path: str) -> str | None:
    """The reason ``path`` cannot be used, or ``None``. Also the check ``validate`` re-runs on
    the path read back from the installed block."""
    if not lexical_ok(path):
        return "bad_path"
    if _directory_problem(Path(path)):
        return "unsafe_directory"
    try:
        got = gateway.read_nofollow(path, MAX_BYTES)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return "symlink" if exc.errno == errno.ELOOP else "unreadable"
    if not got.regular:
        return "not_regular"
    if got.uid != gateway.uid():
        return "foreign_owner"
    if got.mode & 0o020:
        return "group_writable"
    if got.mode & 0o002:
        return "other_writable"
    if got.truncated:
        return "too_large"
    return None


def check(path: str) -> None:
    """Raise a usage error (exit 2, ``details.field`` ``--env-file``) when ``path`` is unusable."""
    reason = problem(path)
    if reason is not None:
        raise CliError("usage", MESSAGES[reason], field=FIELD)
