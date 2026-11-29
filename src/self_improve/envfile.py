"""The ``--env-file`` of ``cron install``: the file cron sources before each command.

Cron runs it as the user, so anyone who can write it or replace it runs code as the user. The
file is checked on one open descriptor (no symlink, regular, owned by the user, not group- or
other-writable, at most 64 KiB), the directories above it get the config directory-chain check,
and its content must be plain assignments (``NAME=value``, optional ``export``, comments and
blank lines; a value is single-quoted, double-quoted without ``$``, a backtick or a backslash, or
an unquoted word of safe characters). Nothing in the file is ever put in a message: a failure is
a fixed reason token.
"""

from __future__ import annotations

import errno
import posixpath
import re
import unicodedata
from pathlib import Path

from . import config, gateway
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
    "bad_content": "The env file holds more than plain assignments.",
}

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_VALUE = r"""(?:'[^']*'|"[^"\\$`]*"|[A-Za-z0-9_@+=:,./%-]*)"""
_ASSIGNMENT = re.compile(rf"(?:export[ \t]+)?{_NAME}={_VALUE}(?:[ \t]+#.*)?")
_COMMENT = re.compile(r"[ \t]*(?:#.*)?")


def _bad_char(ch: str) -> bool:
    return (ch != "\t" and unicodedata.category(ch) in ("Cc", "Cs")) or ch in "\u2028\u2029"


def lexical_ok(path: str) -> bool:
    """Absolute, normalized (no ``.``, ``..`` or empty component, no trailing slash), and free
    of ``%``, control characters and lone surrogates."""
    return (
        path.startswith("/")
        and path != "/"
        and posixpath.normpath(path) == path
        and not path.startswith("//")
        and "%" not in path
        and not any(_bad_char(ch) or ch == "\t" for ch in path)
    )


def content_ok(data: bytes) -> bool:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return all(
        not any(_bad_char(ch) for ch in line)
        and (_COMMENT.fullmatch(line) or _ASSIGNMENT.fullmatch(line))
        for line in text.split("\n")
    )


def _directory_problem(path: Path) -> bool:
    home = Path(gateway.home_dir())
    if home in path.parents:
        chain = [p for p in reversed(path.parents) if p == home or home in p.parents]
    else:
        chain = [path.parent]
    for index, directory in enumerate(chain):
        _, problem = config._check_dir(directory, follow=index == 0 and directory == home)
        if problem:
            return True
    return False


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
    if not content_ok(got.data):
        return "bad_content"
    return None


def check(path: str) -> None:
    """Raise a usage error (exit 2, ``details.field`` ``--env-file``) when ``path`` is unusable."""
    reason = problem(path)
    if reason is not None:
        raise CliError("usage", MESSAGES[reason], field=FIELD)
