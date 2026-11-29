"""The one bounded changed-line counter and the unified hunks (docs/interface.md, Edit rules).

This module is the single place that counts changed lines. The cap rule (``edit.py``), the review
rendering (#17), the markdown line-form rule (#16) and ``show --diff`` all use ``diff_spans`` and
its ``Diff``; nothing else counts lines. Pure functions of text: no I/O, no clock, no subprocess,
no ``difflib``, no ``git apply``, no ``patch``.

How it works (linear in the sizes of the pair regions, never in the file length squared):

1. ``pairs_within_line_bounds`` is the precheck: it bounds the line counts of the pairs *before*
   any region is built, so every later step works on a bounded number of lines.
2. Each span (``pre[start:end]`` replaced by ``new``) is widened to whole lines of ``pre``;
   spans whose line ranges touch or overlap share one region; the post region is the same lines
   with the spans applied.
3. Common leading and trailing whole lines of the pre and post region are trimmed. What remains
   is ``removed`` (pre lines) and ``added`` (post lines); ``changed_lines = removed + added``.
   The count can exceed a minimal diff (a moved line counts twice), never undercut it.
4. One unified hunk per run of regions: three lines of context, and hunks whose contexts touch or
   overlap are merged into one.

Lines are ``str.splitlines(keepends=True)`` lines: a line holds its own terminator and the last
line may have none. A hunk line is measured in UTF-8 bytes, terminator included, before any
escaping; ``Diff.max_line_bytes`` is the longest of them (changed and context lines alike) and
the caller refuses a diff whose longest line is above ``MAX_HUNK_LINE_BYTES``.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import accumulate
from typing import Literal, Protocol

CONTEXT_LINES = 3
"""Lines of unified-diff context around every hunk."""

MAX_HUNK_LINE_BYTES = 2000
"""A hunk line (changed or context) over this many bytes is refused by the caller."""

MIN_CHANGED_LINES_CAP = 6
"""The floor of the changed-line cap: a fixed constant, not a config key."""

NO_NEWLINE_MARKER = "\\ No newline at end of file\n"

_BARE_CR = re.compile(r"\r(?!\n)")

Kind = Literal[" ", "-", "+"]


class SpanLike(Protocol):
    """``edit.Span``: ``pre[start:end]`` is replaced by ``new`` (character offsets)."""

    @property
    def start(self) -> int: ...
    @property
    def end(self) -> int: ...
    @property
    def new(self) -> str: ...


@dataclass(frozen=True)
class HunkLine:
    """One body line of a hunk: ``kind`` is context (space), removed (-) or added (+).

    ``text`` is the line as stored, terminator included (absent only on a final line).
    """

    kind: Kind
    text: str
    terminated: bool = True


@dataclass(frozen=True)
class Hunk:
    """One unified hunk. ``old_start`` and ``new_start`` are 1-based; a zero count uses the
    preceding line number, as in ``diff -u``."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[HunkLine, ...]

    @property
    def header(self) -> str:
        def rng(start: int, count: int) -> str:
            return str(start) if count == 1 else f"{start},{count}"

        return (
            f"@@ -{rng(self.old_start, self.old_count)} +{rng(self.new_start, self.new_count)} @@"
        )

    def render_lines(self) -> list[str]:
        """The hunk as unified-diff lines: the header (no terminator), then each body line as its
        prefix plus its stored text, and a no-newline marker after an unterminated line.

        ``len(render_lines())`` is this hunk's share of the diff length (``display.max_lines``).
        """
        out = [self.header]
        for line in self.lines:
            out.append(line.kind + line.text)
            if not line.terminated:
                out.append(NO_NEWLINE_MARKER)
        return out


@dataclass(frozen=True)
class Diff:
    """The result of ``diff_spans``."""

    hunks: tuple[Hunk, ...]
    pre_lines: int
    """``len(pre.splitlines())``; the ratio uses ``max(1, pre_lines)``."""
    removed: int
    added: int
    max_line_bytes: int
    """The longest hunk line in UTF-8 bytes, terminator included, before escaping (0: no hunk)."""

    @property
    def changed_lines(self) -> int:
        return self.removed + self.added

    @property
    def changed_ratio(self) -> float:
        return self.changed_lines / max(1, self.pre_lines)

    @property
    def diff_lines(self) -> int:
        """Lines of the rendered diff: per hunk its header, its body and its no-newline markers."""
        return sum(len(h.lines) + 1 + sum(not x.terminated for x in h.lines) for h in self.hunks)


# --- the cap and the precheck -----------------------------------------------------------------


def changed_line_cap(pre_lines: int, ratio: float) -> int:
    """The changed-line cap ``max(6, ratio * pre_lines)`` as a whole number of lines.

    A count is a whole number, so ``count <= cap`` holds exactly when ``count <= floor(exact cap)``.
    The product is exact: ``ratio`` is read as its shortest decimal form (``0.3`` is 3/10), so 30%
    of 70 lines is 21 and not 20.999999999999996. ``ratio`` must be a finite number in (0, 1].
    """
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        raise ValueError("ratio must be a finite number")
    if isinstance(ratio, int):
        if ratio != 1:  # an int in (0, 1] is 1; a huge int must not reach float conversion
            raise ValueError("ratio must be above 0 and at most 1")
    elif not math.isfinite(ratio):
        raise ValueError("ratio must be a finite number")
    if not 0 < ratio <= 1:
        raise ValueError("ratio must be above 0 and at most 1")
    if isinstance(pre_lines, bool) or not isinstance(pre_lines, int) or pre_lines < 0:
        raise ValueError("pre_lines must be a non-negative integer")
    share = Fraction(repr(float(ratio))) * pre_lines
    return max(MIN_CHANGED_LINES_CAP, math.floor(share))


def pairs_within_line_bounds(pairs: Sequence[tuple[str, str]], max_lines: int) -> bool:
    """The precheck: every ``old`` and ``new`` has at most ``max_lines`` lines and all of them
    together at most ``2 * max_lines``. False means ``diff_too_long`` with no counting.

    Linear in the text of the pairs. ``new`` is bounded by the caller's text cap and ``old`` is
    already located in the target, so neither is unbounded here.
    """
    if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 1:
        raise ValueError("max_lines must be a positive integer")
    total = 0
    for old, new in pairs:
        n_old, n_new = len(old.splitlines()), len(new.splitlines())
        if n_old > max_lines or n_new > max_lines:
            return False
        total += n_old + n_new
        if total > 2 * max_lines:
            return False
    return True


# --- the counter and the hunks ----------------------------------------------------------------


@dataclass
class _Zone:
    """A run of changed lines: ``pre_lines[p0:p1]`` replaced by ``added``."""

    p0: int
    p1: int
    added: list[str]


@dataclass
class _Region:
    lo: int
    hi: int
    spans: list[SpanLike]


def _validate(pre: str, spans: Sequence[SpanLike]) -> None:
    previous_end = 0
    for s in spans:
        if not 0 <= s.start < s.end <= len(pre):
            raise ValueError("a span must be non-empty and inside the text")
        if s.start < previous_end:
            raise ValueError("spans must be in order and must not overlap")
        previous_end = s.end


def _is_terminated(line: str) -> bool:
    return len(line.splitlines()[0]) < len(line)


def _post_region(pre: str, starts: list[int], region: _Region) -> list[str]:
    begin = starts[region.lo]
    stop = starts[region.hi] if region.hi < len(starts) else len(pre)
    pieces: list[str] = []
    cursor = begin
    for s in region.spans:
        pieces += [pre[cursor : s.start], s.new]
        cursor = s.end
    pieces.append(pre[cursor:stop])
    return "".join(pieces).splitlines(keepends=True)


def _merge_into(regions: list[_Region], i: int) -> None:
    """Merge region ``i + 1`` into ``i`` while their line ranges touch."""
    while i + 1 < len(regions) and regions[i + 1].lo <= regions[i].hi:
        nxt = regions.pop(i + 1)
        regions[i].hi = max(regions[i].hi, nxt.hi)
        regions[i].spans += nxt.spans


def _last_post_char(pre: str, starts: list[int], region: _Region) -> str:
    """The last character of the region's post text ('' if it is empty), without building it."""
    end = starts[region.hi] if region.hi < len(starts) else len(pre)
    for s in reversed(region.spans):
        if end > s.end:
            return pre[end - 1]
        if s.new:
            return s.new[-1]
        end = s.start
    return pre[end - 1] if end > starts[region.lo] else ""


def _regions(
    pre: str, spans: Sequence[SpanLike], lines: list[str], starts: list[int]
) -> list[tuple[_Region, list[str]]]:
    """Whole-line regions with their post lines.

    Touching or overlapping line ranges merge. A region whose post text lacks a line terminator
    would run into the next pre line, so it takes that line in (and merges what it now touches),
    which makes the post lines of a region exactly the post lines of the whole file there. The
    regions are settled first; each post text is built once, so the work is linear.
    """
    regions: list[_Region] = []
    for s in spans:
        lo = bisect_right(starts, s.start) - 1
        hi = bisect_right(starts, s.end - 1)
        regions.append(_Region(lo, hi, [s]))
        if len(regions) > 1:
            _merge_into(regions, len(regions) - 2)
    for i, r in enumerate(regions):
        while r.hi < len(lines):
            last = _last_post_char(pre, starts, r)
            if not last or _is_terminated(last):
                break
            r.hi += 1
            _merge_into(regions, i)
    return [(r, _post_region(pre, starts, r)) for r in regions]


def _zones(pre: str, spans: Sequence[SpanLike], lines: list[str], starts: list[int]) -> list[_Zone]:
    zones = []
    for region, post in _regions(pre, spans, lines, starts):
        lo, hi = region.lo, region.hi
        old = lines[lo:hi]
        lead = 0
        while lead < len(old) and lead < len(post) and old[lead] == post[lead]:
            lead += 1
        tail = 0
        while (
            tail < len(old) - lead
            and tail < len(post) - lead
            and old[len(old) - 1 - tail] == post[len(post) - 1 - tail]
        ):
            tail += 1
        added = post[lead : len(post) - tail]
        if lo + lead == hi - tail and not added:
            continue
        zones.append(_Zone(lo + lead, hi - tail, added))
    return zones


def diff_spans(pre: str, spans: Sequence[SpanLike]) -> Diff:
    """Count the changed lines and build the unified hunks for ``spans`` applied to ``pre``.

    ``spans`` must be non-empty character ranges inside ``pre``, in order and not overlapping
    (touching is fine); anything else is a programmer error (``ValueError``). The caller runs
    ``pairs_within_line_bounds`` first, which is what keeps the work bounded; the cost here is
    linear in the length of ``pre`` plus the lines of the touched regions, with no whole-file
    diff. A bare CR (a CR not followed by LF) in ``pre`` or in a span's ``new`` raises
    ``ValueError``: the edit rules refuse it earlier (``bare_cr``, ``invalid_edit``).
    Does not check the cap or the limits; see ``changed_line_cap`` and ``Diff``.
    """
    spans = list(spans)
    _validate(pre, spans)
    if _BARE_CR.search(pre) or any(_BARE_CR.search(s.new) for s in spans):
        raise ValueError("a bare CR (CR not followed by LF) is not supported")
    lines = pre.splitlines(keepends=True)
    starts = [0, *accumulate(len(x) for x in lines)][:-1]
    zones = _zones(pre, spans, lines, starts)
    removed = sum(z.p1 - z.p0 for z in zones)
    added = sum(len(z.added) for z in zones)

    hunks: list[Hunk] = []
    delta = 0  # post line number minus pre line number at the current position
    i = 0
    while i < len(zones):
        j = i
        while (
            j + 1 < len(zones) and zones[j + 1].p0 - zones[j].p1 <= 2 * CONTEXT_LINES
        ):  # contexts touch or overlap
            j += 1
        group = zones[i : j + 1]
        first, last = group[0], group[-1]
        begin = max(0, first.p0 - CONTEXT_LINES)
        stop = min(len(lines), last.p1 + CONTEXT_LINES)
        body: list[HunkLine] = []

        cursor = begin
        for z in group:
            for k in range(cursor, z.p0):
                body.append(HunkLine(" ", lines[k], k < len(lines) - 1 or _is_terminated(lines[k])))
            for k in range(z.p0, z.p1):
                body.append(HunkLine("-", lines[k], k < len(lines) - 1 or _is_terminated(lines[k])))
            for n, text in enumerate(z.added):
                last_post = z.p1 == len(lines) and n == len(z.added) - 1
                body.append(HunkLine("+", text, (not last_post) or _is_terminated(text)))
            cursor = z.p1
        for k in range(cursor, stop):
            body.append(HunkLine(" ", lines[k], k < len(lines) - 1 or _is_terminated(lines[k])))

        group_removed = sum(z.p1 - z.p0 for z in group)
        group_added = sum(len(z.added) for z in group)
        old_count = stop - begin
        new_count = old_count - group_removed + group_added
        new_begin = begin + delta
        hunks.append(
            Hunk(
                old_start=begin + 1 if old_count else begin,
                old_count=old_count,
                new_start=new_begin + 1 if new_count else new_begin,
                new_count=new_count,
                lines=tuple(body),
            )
        )
        delta += group_added - group_removed
        i = j + 1
    longest = max(
        (len(x.text.encode("utf-8", "surrogatepass")) for h in hunks for x in h.lines), default=0
    )
    return Diff(tuple(hunks), len(lines), removed, added, longest)
