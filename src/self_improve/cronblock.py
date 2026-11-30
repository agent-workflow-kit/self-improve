"""The managed crontab block: build it, find it in a crontab, install and remove it.

The tool owns exactly one block of the user's crontab, from the line ``# self-improve managed``
to the line ``# self-improve managed end``. The crontab is handled as bytes and cut on ``\\n``
only, so everything outside the block (a missing final newline, CRLF line ends, text that is not
UTF-8) comes back unchanged. A marker line is the marker alone, or the marker followed by one
``\\r`` (a crontab saved with CRLF line ends); anything else is an ordinary line, so a marker
inside another line or with trailing text cannot forge a block. Exactly one start line followed
later by exactly one end line, or neither, is well formed; anything else is exit 20
``cron_block_malformed`` and nothing is changed.

Every value that reaches a cron line is quoted for the shell and ``%`` is escaped for cron.
Values that cannot be written safely are refused. All crontab access is in ``gateway.py``.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import stat
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from . import gateway
from .errors import CliError

START = "# self-improve managed"
END = "# self-improve managed end"
ACTOR = "auto:self-improve-cron"
SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
TOOLS_ON_PATH = ("claude-session", "claude")
LINE_MAX = 1000
"""Many cron implementations drop or truncate a line past 1000 bytes."""
DISPLAY_MAX = 65536
"""``schemas/cli/cron-*.json`` cap ``block`` at this many characters."""
PRUNE_HOUR = 3
SCAN_DAILY_HOUR = 2


# --- the block text ----------------------------------------------------------------------------


def minute_for(user: str) -> int:
    """``M``: the first 8 hex digits of the SHA-256 of the user name, modulo 60."""
    digest = hashlib.sha256(user.encode("utf-8", "surrogatepass")).hexdigest()
    return int(digest[:8], 16) % 60


def scan_schedule(scan_every: str, minute: int) -> str:
    """The five schedule fields for ``--scan-every`` (a value ``idgrammar.scan_every_arg`` took)."""
    digits = scan_every.rstrip("mh")
    number = int(digits)
    if scan_every.endswith("h") or (scan_every.endswith("m") and number == 60):
        hours = 1 if scan_every.endswith("m") else number
        if hours == 24:
            return f"{minute} {SCAN_DAILY_HOUR} * * *"
        return f"{minute} */{hours} * * *"
    minutes = ",".join(str(m) for m in range(minute % number, 60, number))
    return f"{minutes} * * * *"


def _bad_char(ch: str) -> bool:
    """A character that must not reach a cron line: a control character (newline, CR, NUL, tab,
    DEL, C1), a line or paragraph separator, a bidirectional control or a lone surrogate."""
    return unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") or ch in _BIDI


_BIDI = frozenset("؜‎‏‪‫‬‭‮⁦⁧⁨⁩")


def line_safe(value: str) -> bool:
    """Whether ``value`` can sit in a cron line: no bad character and no backslash (cron has no
    way to write a backslash before a ``%``)."""
    return "\\" not in value and not any(_bad_char(ch) for ch in value)


def tool_dirs(path_env: str) -> list[str]:
    """The directory of the first ``claude-session`` and of the first ``claude`` found on the
    installing process's ``PATH`` (absolute entries only), skipping any that cannot be written
    into a cron line."""
    found: list[str] = []
    for tool in TOOLS_ON_PATH:
        for directory in path_env.split(os.pathsep):
            if not directory.startswith("/"):
                continue
            try:
                info = os.stat(os.path.join(directory, tool))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_mode & 0o111:
                clean = os.path.normpath(directory)
                if line_safe(clean) and ":" not in clean:
                    found.append(clean)
                break
    return found


def path_value(home: str, path_env: str) -> str:
    """``<home>/.local/bin:<tool dirs>:/usr/local/bin:/usr/bin:/bin``, without duplicates."""
    if not home.startswith("/") or not line_safe(home) or ":" in home:
        raise CliError("internal", "The home directory cannot be written into a cron line.")
    directories = [os.path.join(home, ".local", "bin"), *tool_dirs(path_env), *SYSTEM_PATH]
    return os.pathsep.join(dict.fromkeys(directories))


def cron_command(path: str, env_file: str | None, verb: str) -> str:
    """The command field: ``/bin/sh -c '<script>'`` with ``%`` written as ``\\%``."""
    script = f"PATH={shlex.quote(path)}; export PATH; "
    if env_file is not None:
        script += f". {shlex.quote(env_file)}; "
    script += f"exec self-improve {verb} --quiet --actor {ACTOR}"
    return f"/bin/sh -c {shlex.quote(script)}".replace("%", "\\%")


def build_block(
    *,
    user: str,
    home: str,
    path_env: str,
    scan_every: str | None,
    env_file: str | None,
) -> str:
    """The managed block, ending with a newline. Raises ``CliError`` for a value that cannot be
    written (a usage error naming ``--env-file`` for a line that is too long)."""
    minute = minute_for(user)
    path = path_value(home, path_env)
    lines = [START]
    if scan_every is not None:
        lines.append(f"{scan_schedule(scan_every, minute)} {cron_command(path, env_file, 'scan')}")
    lines.append(f"{minute} {PRUNE_HOUR} * * * {cron_command(path, env_file, 'prune')}")
    lines.append(END)
    for line in lines:
        if len(line.encode("utf-8", "surrogatepass")) > LINE_MAX:
            if env_file is not None:
                raise CliError("usage", "A cron line would be too long.", field="--env-file")
            raise CliError("internal", "A cron line would be too long.")
    return "\n".join(lines) + "\n"


# --- reading a block back ----------------------------------------------------------------------


@dataclass(frozen=True)
class BlockInfo:
    """What an installed block says: whether it has a scan line and the env file it sources."""

    has_scan: bool
    env_file: str | None


class BlockUnreadable(Exception):
    """The block is not in the tool's own format (edited by hand)."""


def _script_of(command: str) -> str:
    words = shlex.split(command.replace("\\%", "%"))
    if len(words) != 3 or words[0] != "/bin/sh" or words[1] != "-c":
        raise BlockUnreadable
    return words[2]


def _script_words(script: str) -> list[str]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";")
    lexer.whitespace_split = True
    return list(lexer)


def parse_block(block: bytes) -> BlockInfo:
    """Read the scan line and the env file path from a block written by ``build_block`` (the
    inverse of ``cron_command``'s quoting)."""
    has_scan = False
    env_file: str | None = None
    for raw in block.decode("utf-8", "replace").split("\n"):
        line = raw.rstrip("\r")
        if not line or line.startswith("#"):
            continue
        fields = line.split(None, 5)
        if len(fields) != 6:
            raise BlockUnreadable
        try:
            words = _script_words(_script_of(fields[5]))
        except ValueError:
            raise BlockUnreadable from None
        if any(a == "self-improve" and b == "scan" for a, b in zip(words, words[1:], strict=False)):
            has_scan = True
        for i, word in enumerate(words[:-2]):
            if word == "." and words[i + 2] == ";":
                env_file = words[i + 1]
    return BlockInfo(has_scan, env_file)


# --- finding the block -------------------------------------------------------------------------


@dataclass(frozen=True)
class Split:
    """A crontab cut at its block: ``before`` and ``after`` are whole lines (``after`` may end
    in a line with no newline), ``block`` runs from the start line to the end line."""

    before: bytes
    block: bytes | None
    after: bytes


def _lines(data: bytes) -> list[bytes]:
    parts = data.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _is_marker(line: bytes, marker: str) -> bool:
    body = line[:-1] if line.endswith(b"\n") else line
    if body.endswith(b"\r"):
        body = body[:-1]
    return body == marker.encode("ascii")


def malformed() -> CliError:
    return CliError("refused.cron_block_malformed")


def split_crontab(data: bytes) -> Split:
    lines = _lines(data)
    starts = [i for i, line in enumerate(lines) if _is_marker(line, START)]
    ends = [i for i, line in enumerate(lines) if _is_marker(line, END)]
    if not starts and not ends:
        return Split(data, None, b"")
    if len(starts) != 1 or len(ends) != 1 or ends[0] < starts[0]:
        raise malformed()
    first, last = starts[0], ends[0]
    return Split(
        b"".join(lines[:first]),
        b"".join(lines[first : last + 1]),
        b"".join(lines[last + 1 :]),
    )


def install_into(data: bytes, block: str) -> tuple[bytes, str]:
    """``(new crontab, action)``: ``installed``, ``replaced`` or ``unchanged``."""
    wanted = block.encode("utf-8", "surrogatepass")
    split = split_crontab(data)
    if split.block is None:
        head = data if not data or data.endswith(b"\n") else data + b"\n"
        return head + wanted, "installed"
    if split.block.rstrip(b"\n") == wanted.rstrip(b"\n"):
        return data, "unchanged"
    return split.before + wanted + split.after, "replaced"


def remove_from(data: bytes) -> tuple[bytes, str, bytes]:
    """``(new crontab, action, removed block)``: ``removed`` or ``absent``."""
    split = split_crontab(data)
    if split.block is None:
        return data, "absent", b""
    return split.before + split.after, "removed", split.block


def display(block: bytes) -> str:
    """Block text for output: a block read from the crontab is untrusted, so anything but a
    newline that is not printable becomes ``?`` and the length is capped."""
    text = block.decode("utf-8", "replace")
    shown = "".join(
        ch if ch == "\n" or (unicodedata.category(ch)[0] not in "CZ" or ch == " ") else "?"
        for ch in text
    )
    return shown[:DISPLAY_MAX]


# --- reading and writing through the gateway --------------------------------------------------


def unavailable() -> CliError:
    return CliError("failed.crontab_unavailable")


def read_crontab() -> bytes:
    """The user's crontab; ``b""`` when there is none. ``crontab -l`` exits 1 and says "no
    crontab" when there is none; any other failure (not installed, a refusal, a timeout, output
    over the cap) is exit 12, never treated as an empty crontab that a write would replace."""
    result = gateway.crontab_read()
    if result.ok:
        return result.stdout
    if (
        result.returncode == 1
        and not result.stdout
        and not result.timed_out
        and not result.truncated
        and b"no crontab" in result.stderr.lower()
    ):
        return b""
    raise unavailable()


def write_crontab(data: bytes) -> None:
    if not gateway.crontab_write(data).ok:
        raise unavailable()


ATTEMPTS = 3


def edit(compute: Callable[[bytes], tuple[bytes, str, str]], *, dry_run: bool) -> tuple[str, str]:
    """Read, compute and (unless ``dry_run``) write the crontab; ``compute(data)`` returns
    ``(new data, action, shown block)``. ``crontab`` has no lock, so the crontab is read again
    before the write and the edit redone when it changed (``ATTEMPTS`` times), and after the
    write the whole crontab is read back and compared with what was written: any difference
    (including an edit made by someone else meanwhile) is exit 12 ``crontab_unavailable``, which
    is safe to retry. An edit made between the second read and the write is not detected."""
    for _ in range(ATTEMPTS):
        current = read_crontab()
        new, action, shown = compute(current)
        unchanged = new == current
        if dry_run or unchanged:
            return action, shown
        if read_crontab() != current:
            continue
        write_crontab(new)
        if read_crontab() != new:
            raise unavailable()
        return action, shown
    raise unavailable()
