"""One append-only JSON-lines writer for ``audit.jsonl`` and ``log.jsonl``.

Rules, all enforced here so the two record modules cannot differ:

* The file lives directly in the checked state directory, mode 0600, one link, owned by the user;
  a symlink, a FIFO or any other file kind in its place is exit 20 ``state_unsafe`` and nothing
  is written (``gateway.open_log_append`` checks the opened descriptor, not just the path).
* Appenders are serialized by an ``flock`` on ``locks/<name>.lock``, so the "no outcome record
  yet" test and the append of ``AuditPair.finish`` are one step, and two processes never
  interleave bytes.
* A record is one line of ASCII (``ensure_ascii``), written with a single ``write`` loop on an
  ``O_APPEND`` descriptor, then ``fsync``-ed before the call returns. A caller may therefore write
  to a user file after ``append`` returns. If the write or the sync fails, the file is cut back
  to its previous size (best effort) and the call raises ``failed.store_unwritable``.
* A crash can leave a torn last line (no newline). The next append starts with a newline, so the
  fragment stays a line of its own; readers skip every line that is not a JSON object.
* No rotation: the logs only grow; ``prune`` and ``forget`` leave them alone, and the log and lock
  files are 0600 whatever the umask (interface.md, Files, Audit and Log).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import gateway, statedir
from .errors import CliError

MAX_LINE_BYTES = 65536
"""Records are small (ids, hashes and one path of at most 4096 characters); more is a bug."""
LOCK_WAIT_SECONDS = 10.0

Predicate = Callable[[list[dict[str, Any]]], bool]


def encode(record: Mapping[str, Any]) -> bytes:
    """One line: compact JSON, ASCII only (non-ASCII text is ``\\u``-escaped), newline-ended."""
    text = json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    line = text.encode("ascii") + b"\n"
    if len(line) > MAX_LINE_BYTES:
        raise ValueError("log record is too large")
    return line


def parse(data: bytes) -> list[dict[str, Any]]:
    """The JSON-object lines of ``data``; torn, malformed or non-object lines are skipped."""
    records: list[dict[str, Any]] = []
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _unreadable(exc: BaseException) -> CliError:
    return CliError(
        "failed.store_unwritable",
        f"A log file cannot be read ({type(exc).__name__}).",
    )


def _unwritable(exc: BaseException) -> CliError:
    return CliError(
        "failed.store_unwritable",
        f"A log file cannot be written ({type(exc).__name__}).",
    )


def _unsafe(path: Path) -> CliError:
    return CliError("refused.state_unsafe", f"The state directory is unsafe (log_file): {path}")


def _path(name: str, *, create: bool) -> tuple[Path, statedir.StateDir] | None:
    if create:
        state = statedir.ensure_state_dir()
    else:
        existing = statedir.existing_state_dir()
        if existing is None:
            return None
        state = existing
    return state.root / name, state


def size(name: str) -> int:
    """Current size of the log in bytes (0 when it does not exist yet).

    Taken under the append lock, so a concurrent append that fails and cuts the file back cannot
    leave the returned offset beyond the end of the file. No lock file exists before the first
    append; then the log does not exist either and the size is 0.
    """
    located = _path(name, create=False)
    if located is None:
        return 0
    path, state = located
    if not os.path.lexists(state.locks) or not os.path.lexists(path):
        return 0
    try:
        with gateway.file_lock(state.locks / f"{name}.lock", timeout=LOCK_WAIT_SECONDS):
            return gateway.log_size(path)
    except gateway.LockTimeout as exc:
        raise _unreadable(exc) from exc
    except gateway.GatewayError as exc:
        raise _unsafe(path) from exc
    except OSError as exc:
        raise _unreadable(exc) from exc


def read_from(name: str, offset: int = 0) -> list[dict[str, Any]]:
    """The records from byte ``offset`` on (``[]`` when the file does not exist)."""
    located = _path(name, create=False)
    if located is None:
        return []
    try:
        data = gateway.read_log_from(located[0], offset)
    except gateway.GatewayError as exc:
        raise _unsafe(located[0]) from exc
    except OSError as exc:
        raise _unreadable(exc) from exc
    return [] if data is None else parse(data)


def append(
    name: str,
    record: Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    *,
    unless: Predicate | None = None,
    offset: int = 0,
) -> bool:
    """Append ``record`` durably; ``False`` (nothing written) when ``unless`` says to skip.

    ``unless`` receives the records already in the file from byte ``offset`` and runs under the
    append lock, so the check and the append cannot be interleaved by another appender.
    ``record`` may be a callable, called only after ``unless`` let the append through.
    Raises ``CliError`` ``failed.store_unwritable`` or ``refused.state_unsafe``.
    """
    line = None if callable(record) else encode(record)
    located = _path(name, create=True)
    assert located is not None
    path, state = located
    try:
        with gateway.file_lock(state.locks / f"{name}.lock", timeout=LOCK_WAIT_SECONDS):
            return _locked_append(path, line, record, unless, offset)
    except gateway.LockTimeout as exc:
        raise _unwritable(exc) from exc
    except gateway.GatewayError as exc:
        raise _unsafe(path) from exc
    except OSError as exc:
        raise _unwritable(exc) from exc


def _locked_append(
    path: Path,
    line: bytes | None,
    record: Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    unless: Predicate | None,
    offset: int,
) -> bool:
    fd = gateway.open_log_append(path)
    try:
        before = os.fstat(fd).st_size
        if unless is not None:
            existing = _pread_all(fd, max(offset, 0), before)
            if unless(parse(existing)):
                return False
        if line is None:
            line = encode(record() if callable(record) else record)
        if before > 0 and os.pread(fd, 1, before - 1) != b"\n":
            line = b"\n" + line  # keep a torn fragment on a line of its own
        try:
            _write_all(fd, line)
            os.fsync(fd)
        except BaseException:
            try:
                os.ftruncate(fd, before)
            except OSError:
                pass
            raise
        return True
    finally:
        os.close(fd)


def _pread_all(fd: int, start: int, end: int) -> bytes:
    chunks: list[bytes] = []
    position = start
    while position < end:
        chunk = os.pread(fd, min(1 << 20, end - position), position)
        if not chunk:
            break
        chunks.append(chunk)
        position += len(chunk)
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]
