"""The plan of an ``accept`` or ``undo`` and its hash (docs/interface.md, Plan hash).

``plan_sha256`` is the SHA-256 of the canonical JSON (sorted keys, no whitespace, ASCII) of the
plan document. JSON strings are quoted and escaped, so no field can run into the next one: a
path holding quotes or commas, or two hashes whose characters are shuffled across the boundary,
encode differently. Everything that decides what is written is in the document: the action, the
proposal, its revision, the target's path, parent, tier, pre-image hash and size, the hash of the
stored pairs and the hash of the resulting bytes.

What the reviewer saw beyond that (the rendered review and the one-line summary, so the warnings
too) is bound by ``review_digest``; it is not part of the documented plan hash, but the confirmed
plan carries it so a later step can detect a change in what was shown.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from . import idgrammar, render, targets

VERSION = 1
ACTIONS = ("accept", "undo")
MAX_SIZE = 4_294_967_296
MAX_REVISION = 1000


def canonical_json(value: Any) -> bytes:
    """Sorted keys, no whitespace, ASCII only; NaN and infinity are refused."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def _sha_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def edit_sha256(pairs: Sequence[tuple[str, str]]) -> str:
    """The hash of the stored pairs as ``[{"new", "old"}]`` in stored order."""
    if not pairs:
        raise ValueError("an edit has at least one pair")
    items: list[dict[str, str]] = []
    for old, new in pairs:
        if not isinstance(old, str) or not isinstance(new, str):
            raise ValueError("a pair is two strings")
        items.append({"new": new, "old": old})
    return _sha_of(items)


def review_digest(review: str, summary_line: str) -> str:
    """The hash of what the reviewer was shown: the review view and the summary line."""
    return _sha_of({"review": review, "summary": summary_line})


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and idgrammar.SHA256_RE.fullmatch(value) is not None


def _is_int(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


@dataclass(frozen=True)
class Plan:
    """What an ``accept`` or ``undo`` would write. Invalid input raises ``ValueError``."""

    action: str
    proposal_id: str
    revision: int
    path: str
    tier: str
    pre_sha256: str
    """Hash of the bytes the write replaces (for ``undo``: the current target)."""
    size: int
    """Byte length of the bytes the write replaces."""
    edit_sha256: str | None
    """For ``accept`` the hash of the stored pairs; ``None`` for ``undo``."""
    post_sha256: str
    """Hash of the bytes written (for ``undo``: the stored pre-image hash)."""

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError("unknown action")
        if idgrammar.PROPOSAL_ID_RE.fullmatch(self.proposal_id) is None:
            raise ValueError("bad proposal id")
        if not _is_int(self.revision, 1, MAX_REVISION):
            raise ValueError("bad revision")
        if (
            not isinstance(self.path, str)
            or targets.path_error(self.path) is not None
            or self.path == "/"
            or self.path != targets.normalize_path(self.path, home="/", cwd="/")
        ):
            raise ValueError("the path must be absolute and normalized")
        if self.tier not in render.PLAN_TIERS:
            raise ValueError("a plan has the ordinary or the sensitive tier")
        if not _is_sha(self.pre_sha256) or not _is_sha(self.post_sha256):
            raise ValueError("bad hash")
        if not _is_int(self.size, 0, MAX_SIZE):
            raise ValueError("bad size")
        if self.action == "accept" and not _is_sha(self.edit_sha256):
            raise ValueError("an accept plan needs the edit hash")
        if self.action == "undo" and self.edit_sha256 is not None:
            raise ValueError("an undo plan has no edit hash")

    @property
    def parent(self) -> str:
        head = self.path.rsplit("/", 1)[0]
        return head or "/"

    def document(self) -> dict[str, Any]:
        """The plan as ``schemas/defs.json#/$defs/plan`` (a fresh copy each call)."""
        return {
            "v": VERSION,
            "action": self.action,
            "proposal_id": self.proposal_id,
            "revision": self.revision,
            "target": {
                "path": self.path,
                "parent": self.parent,
                "tier": self.tier,
                "pre_sha256": self.pre_sha256,
                "size": self.size,
            },
            "edit_sha256": self.edit_sha256,
            "post_sha256": self.post_sha256,
        }

    def sha256(self) -> str:
        return _sha_of(self.document())
