"""``export``: the audit log printed as it is on disk, one JSON line per record.

Read-only. The output is the file's own bytes for every line that is a well-formed audit record
(``audit.record_valid``) and, with ``--since``, whose ``ts`` is not before the cutoff. A torn or
malformed line (a crash can leave a fragment) is skipped and counted, never printed: only
patterned ids, hashes, enums, booleans and the target path survive the check, and a line must be
printable ASCII, so nothing a terminal could interpret is ever written. awkit pairs the
``attempted`` and outcome records by ``attempt_id``; a record is selected by its own ``ts`` only,
so a pair that straddles the cutoff yields one record.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import audit, gateway, listing, statedir, store
from .errors import CliError, usage

_DURATION = re.compile(r"([1-9][0-9]{0,4})([hd])(?![\s\S])")
_ISO = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]{1,9})?Z(?![\s\S])"
)
_PRINTABLE = re.compile(rb"[\x20-\x7e]+")


def since_arg(value: str) -> str:
    """``--since WHEN`` as given, when it is an ISO timestamp (``2026-06-01T12:00:00Z``, optional
    fraction, always UTC) or a duration ``<n>h`` / ``<n>d``; anything else is exit 2."""
    if _DURATION.fullmatch(value) is None and not _iso_ok(value):
        raise usage("--since")
    return value


def _iso_ok(value: str) -> bool:
    match = _ISO.fullmatch(value)
    if match is None:
        return False
    try:
        datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


def cutoff(since: str, now: datetime) -> str:
    """The sortable cutoff timestamp of an already validated ``--since`` value."""
    duration = _DURATION.fullmatch(since)
    if duration is None:
        return listing.sortable(since)
    unit = timedelta(hours=1) if duration.group(2) == "h" else timedelta(days=1)
    try:
        return listing.sortable(
            store.format_ts((now - int(duration.group(1)) * unit).astimezone(UTC))
        )
    except OverflowError:
        return listing.sortable("0001-01-01T00:00:00Z")


@dataclass(frozen=True)
class Export:
    lines: list[bytes]
    """The selected lines, each without its newline."""
    skipped: int
    """Lines that are not well-formed audit records (not printed)."""


def _unsafe(path: Path) -> CliError:
    return CliError("refused.state_unsafe", f"The state directory is unsafe (log_file): {path}")


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """``object_pairs_hook``: a repeated key would be validated by its last value only."""
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key")
    return record


def select(data: bytes, since_cutoff: str | None) -> Export:
    lines: list[bytes] = []
    skipped = 0
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        if _PRINTABLE.fullmatch(line) is None:
            skipped += 1
            continue
        try:
            record = json.loads(line, object_pairs_hook=_no_duplicates)
        except (ValueError, RecursionError):
            skipped += 1
            continue
        if not isinstance(record, dict) or not audit.record_valid(record):
            skipped += 1
            continue
        if since_cutoff is not None and listing.sortable(record["ts"]) < since_cutoff:
            continue
        lines.append(line)
    return Export(lines, skipped)


def read(since: str | None, now: datetime) -> Export:
    """The export of the audit log (empty when there is no state directory or file)."""
    state = statedir.existing_state_dir()
    if state is None:
        return Export([], 0)
    path = state.root / audit.NAME
    try:
        data = gateway.read_log_from(path)
    except gateway.GatewayError as exc:
        raise _unsafe(path) from exc
    except OSError as exc:
        raise CliError(
            "failed.store_unwritable", f"The audit log cannot be read ({type(exc).__name__})."
        ) from exc
    if data is None:
        return Export([], 0)
    return select(data, None if since is None else cutoff(since, now))
