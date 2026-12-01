"""A pinned copy of notice-route's input rules for a hook payload (tag v0.33.2, docs/interface.md,
"Input shapes" and "Untrusted text"; ``schemas/defs.json`` label grammar).

Used by the contract tests when the real ``notice-route`` is not installed. It is a copy of the
documented rules, not of the router's code: refresh it by hand against a newer tag (read with
``git show <tag>:docs/interface.md`` in the sibling checkout after ``git fetch --tags``).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

MAX_BYTES = 1048576
MAX_DEPTH = 16
MAX_LABELS_EXAMINED = 64
HOOK_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
SOURCE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}=[A-Za-z0-9._:/#@+=,-]{0,256}")
PLAIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#-]{0,255}")
INT64 = 2**63


class Rejected(ValueError):
    """The router would exit 20 (``payload_invalid`` or ``payload_unrecognized``)."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise Rejected("duplicate key")
    return dict(pairs)


def _reject_constant(name: str) -> Any:
    raise Rejected(f"constant {name}")


def _depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 0


def _check_numbers(value: Any) -> None:
    if isinstance(value, dict):
        for v in value.values():
            _check_numbers(v)
    elif isinstance(value, list):
        for v in value:
            _check_numbers(v)
    elif isinstance(value, int) and not isinstance(value, bool) and not -INT64 <= value < INT64:
        raise Rejected("integer out of range")
    elif isinstance(value, float) and not math.isfinite(value):
        raise Rejected("float overflow")  # ``1e999``: the router's ``_parse_float`` rejects it


def check(text: str) -> dict[str, Any]:
    """Apply the reader's rules to the stdin text of a hook payload; returns what the router
    reads: ``source``, ``hook``, ``labels_ignored``, ``event_id_plain``, ``object_id_plain``.
    Raises ``Rejected`` where the router exits 20."""
    raw = text.encode("utf-8")
    if len(raw) > MAX_BYTES or raw.startswith(b"\xef\xbb\xbf"):
        raise Rejected("size or byte-order mark")
    try:
        doc = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except json.JSONDecodeError:
        raise Rejected("invalid JSON") from None
    if not isinstance(doc, dict) or _depth(doc) > MAX_DEPTH:
        raise Rejected("not an object, or too deep")
    _check_numbers(doc)
    tool, hook = doc.get("tool"), doc.get("hook")
    if not (isinstance(tool, str) and isinstance(hook, str)):
        raise Rejected("payload_unrecognized")
    if not HOOK_RE.fullmatch(hook) or not SOURCE_RE.fullmatch(tool):
        raise Rejected("/hook or /tool")
    ignored = 0
    if "labels" not in doc:  # absent: nothing ignored
        labels: Any = []
    else:
        labels = doc["labels"]
    if not isinstance(labels, list):
        ignored = 1  # present but not a list
    else:
        seen: set[str] = set()
        for item in labels[:MAX_LABELS_EXAMINED]:
            if isinstance(item, str) and LABEL_RE.fullmatch(item):
                seen.add(item)
            else:
                ignored += 1
        ignored += max(0, len(labels) - MAX_LABELS_EXAMINED)
    event, obj = doc.get("event_id"), doc.get("object_id")

    def plain(v: Any) -> bool:
        if isinstance(v, bool):
            return False
        return isinstance(v, int) or (isinstance(v, str) and bool(PLAIN_RE.fullmatch(v)))

    return {
        "source": tool,
        "hook": hook,
        "labels_ignored": ignored,
        "event_id_plain": plain(event),
        "object_id_plain": plain(obj),
        "text_allowed": doc.get("reads_third_party") is False and doc.get("tainted") is False,
    }
