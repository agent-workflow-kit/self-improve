"""The markdown line-form rule (docs/interface.md, Edit rules, "Markdown targets").

An edit to a markdown target may only add or remove lines of a closed set of forms, so no edit
can turn a file in the ordinary tier into one that runs code. The tool never decides trust by
parsing frontmatter and comparing keys; this module reads the ``-`` and ``+`` lines of the bounded
hunks (``hunks.Diff``, the one changed-line counter) and the two images, and nothing else.

Pure functions of text: no I/O, no clock, no subprocess. ``edit.apply_pairs`` calls ``check`` at
draft time and again at ``accept`` (the same function: it is an integrity rule). Artifact
validation (#27) reuses ``is_markdown`` and ``added_line_violation``.

Line numbers: hunks number lines like ``str.splitlines`` (which also breaks on ``\\x0b``, ``\\x0c``,
``\\x85``, U+2028 and U+2029), the frontmatter reader splits on LF only. A target may hold such a
character already (the edit rules refuse them in new text only), so every hunk line is mapped to
the whole LF line that holds it, and both the whole line and the fragment are screened for the
``!`` and ``@`` forms (a superset: it can only refuse more).
"""

from __future__ import annotations

import re
from bisect import bisect_right
from itertools import accumulate
from typing import NamedTuple

from self_improve import hunks, parse

FRONTMATTER_KEY = "frontmatter_key"
EXEC_OR_IMPORT_LINE = "exec_or_import_line"
RULES = (FRONTMATTER_KEY, EXEC_OR_IMPORT_LINE)
"""The ``details.rule`` values this module produces."""

FENCE = parse.FENCE
FM_LINE = parse.FM_LINE
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
"""A whole token that is a plain email address; use with ``fullmatch``."""
_BANG_START = re.compile(r"\s*!")
_NOT_TOKEN_SEPARATOR = re.compile(r"[^ \t\r\n]+")


class Violation(NamedTuple):
    """A refused edit: ``rule`` is from ``RULES``; ``detail`` never quotes edit text."""

    rule: str
    detail: str


def is_markdown(name: str) -> bool:
    """True for a target whose base name ends in ``.md`` (any case; any tier)."""
    return name.lower().endswith(".md")


def added_line_violation(line: str) -> str | None:
    """The reason an added line is refused as ``exec_or_import_line``, or ``None``.

    Refused: a line whose characters before the first ``!`` are all Unicode
    whitespace (any count, none included), a line with ``!`` next to a
    backtick, and a token (a run of characters other than space, tab, CR and LF) with ``@``
    followed by any other character unless the whole token is an email address. Lookalike
    characters (fullwidth, zero width) are not ``!`` or ``@`` and are not matched.
    """
    if _BANG_START.match(line):
        return "a line starts with an exclamation mark"
    if "!`" in line or "`!" in line:
        return "an exclamation mark is next to a backtick"
    for token in _NOT_TOKEN_SEPARATOR.findall(line):
        at = token.find("@")
        if at < 0:
            continue
        if token.rfind("@") == len(token) - 1 and token.count("@") == 1:
            continue  # a lone trailing at sign has no character after it
        if not EMAIL.fullmatch(token):
            return "an at sign is followed by another character in a token that is not an email"
    return None


class _Image:
    """One text with its LF lines, its frontmatter zone and its splitlines-to-LF line map."""

    def __init__(self, text: str) -> None:
        self.lines = parse.split_lines(text)
        self.zone = parse.frontmatter_zone(text)
        sl = text.splitlines(keepends=True)
        self._sl_starts = [0, *accumulate(len(x) for x in sl)][:-1]
        lf_starts = [0, *accumulate(len(x) for x in self.lines)][:-1]
        self._lf_starts = lf_starts

    def lf_index(self, sl_index: int) -> int:
        """The index of the LF line that holds the splitlines line ``sl_index``."""
        return bisect_right(self._lf_starts, self._sl_starts[sl_index]) - 1

    def frozen_text(self) -> list[str]:
        return [self.lines[i] for i in sorted(self.zone.frozen)]

    def zone_lines(self) -> list[str]:
        return [self.lines[i] for i in self.zone.zone]


def _changed(
    hunk: hunks.Hunk, pre: _Image, post: _Image
) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """The removed (pre) and added (post) lines of a hunk as (LF line index, fragment text)."""
    old_i, new_i = hunk.old_start - 1, hunk.new_start - 1
    removed: list[tuple[int, str]] = []
    added: list[tuple[int, str]] = []
    for line in hunk.lines:
        if line.kind == " ":
            old_i += 1
            new_i += 1
        elif line.kind == "-":
            removed.append((pre.lf_index(old_i), line.text))
            old_i += 1
        else:
            added.append((post.lf_index(new_i), line.text))
            new_i += 1
    return removed, added


def _check_hunk(hunk: hunks.Hunk, pre: _Image, post: _Image) -> Violation | None:
    removed, added = _changed(hunk, pre, post)
    removed_whole = sorted({i for i, _ in removed})
    added_whole = sorted({i for i, _ in added})
    texts = [
        *(pre.lines[i] for i in removed_whole),
        *(t for _, t in removed),
        *(post.lines[i] for i in added_whole),
        *(t for _, t in added),
    ]
    if any(FENCE.fullmatch(t) for t in texts):
        return Violation(FRONTMATTER_KEY, "an edit adds or removes a fence-like line")
    if any(i in pre.zone.frozen for i in removed_whole) or any(
        i in post.zone.frozen for i in added_whole
    ):
        return Violation(FRONTMATTER_KEY, "an edit changes a frozen line")
    in_zone = [pre.lines[i] for i in removed_whole if i in pre.zone.zone] + [
        post.lines[i] for i in added_whole if i in post.zone.zone
    ]
    if any(not FM_LINE.fullmatch(t) for t in in_zone):
        return Violation(FRONTMATTER_KEY, "an edit changes a frontmatter line of another form")
    for text in [*(post.lines[i] for i in added_whole), *(t for _, t in added)]:
        reason = added_line_violation(text.rstrip("\r\n"))
        if reason is not None:
            return Violation(EXEC_OR_IMPORT_LINE, reason)
    return None


def check(pre: str, post: str, diff: hunks.Diff) -> Violation | None:
    """Apply the markdown rule to ``pre`` and ``post`` (the images) and their bounded ``diff``.

    Returns the first violation or ``None``. Call only for a markdown target.
    """
    before, after = _Image(pre), _Image(post)
    for hunk in diff.hunks:
        violation = _check_hunk(hunk, before, after)
        if violation is not None:
            return violation
    # the frozen lines (up to the opener and the first non-blank line) must read the same in both
    # images: an edit that only deletes lines above a far fence-like line would otherwise pull it
    # inside the first 20 lines and make it an opener without touching a line of the rule's sets
    if before.frozen_text() != after.frozen_text():
        return Violation(FRONTMATTER_KEY, "the frozen lines differ between the images")
    # a zone from the no-opener branches is restriction-only: the hunk-level FM_LINE check applies,
    # the mapping/duplicate-key/parse check does not
    if after.zone.opened and not parse.zone_is_valid(after.zone_lines()):
        return Violation(
            FRONTMATTER_KEY,
            "the frontmatter zone repeats a key, holds a foreign line break or is not a mapping",
        )
    return None
