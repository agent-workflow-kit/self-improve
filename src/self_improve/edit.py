"""The edit engine: validate exact find/replace pairs and apply them to target bytes.

Everything here is a pure function of bytes and text: no files, no clock, no subprocess, no
shell, no ``git apply`` or ``patch`` (a lint test bans those imports). Callers read the target
(bounded) and pass its bytes; the result is the new bytes and their hash, or an ``InvalidEdit``
carrying one rule name from the closed set in ``docs/interface.md`` (Edit rules).

Pipeline of ``apply_pairs`` (the first failure wins, in this order):

1. caps on the pair list and the ``new`` text (draft time only);
2. per pair: ``old`` non-empty, differs from ``new``, no ``old`` twice, found exactly once;
3. no overlapping spans;
4. per ``new``: line endings, then characters, then the secret screen;
5. apply, then the result checks: size cap (draft only), byte-order mark, line endings, final
   newline, the structured parse rule;
6. the bounded line count (``hunks.py``): the precheck of the pairs' line counts runs after step 3
   and before step 4; after the parse check the changed-line cap (``ratio``, draft only) and the
   rendered diff length and hunk line length (``diff_too_long``, draft and accept);
7. at ``accept`` the stored ``post_sha256`` must equal the recomputed one.

Positions are character offsets into the decoded target. UTF-8 is self-synchronizing, so
applying the same splices to the bytes would give the same result; the text form is used so every
rule sees characters.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from self_improve import hunks, mdrule, parse, secrets

BOM = "﻿"
RULES = (
    "old_not_unique",
    "old_not_found",
    "old_equals_new",
    "overlap",
    "too_many_pairs",
    "refused_char",
    "line_ending",
    "final_newline",
    "too_large",
    "post_mismatch",
    "ratio",
    "diff_too_long",
    secrets.RULE,
    "parse",
    *mdrule.RULES,
)
"""The rules this module can produce (``mdrule.RULES``: the markdown line-form rule)."""

TARGET_RULES = ("not_utf8", "nul_byte", "target_too_large", "bare_cr", "mixed_line_endings")
"""Why ``decode_target`` refuses a target (``refused_target`` details.rule at the call site)."""

Mode = Literal["draft", "accept"]

REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})
INVISIBLE = frozenset(
    {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
)
"""The listed invisible code points that no category catches (some are ``Lo`` or ``Mn``)."""

_BARE_LF = re.compile(r"(?<!\r)\n")
_BARE_CR = re.compile(r"\r(?!\n)")


class Pair(NamedTuple):
    """One find/replace pair; both are text."""

    old: str
    new: str


@dataclass(frozen=True)
class EditLimits:
    """The caps the engine reads (``limits.*`` and ``display.max_lines`` of the config)."""

    max_pairs: int = 20
    new_text_max_bytes: int = 65_536
    target_max_bytes: int = 262_144
    max_changed_ratio: float = 0.30
    """``limits.max_changed_ratio``: a number above 0 and at most 1."""
    max_diff_lines: int = 600
    """``display.max_lines``: the rendered diff may have at most this many lines."""

    def __post_init__(self) -> None:
        for name in ("max_pairs", "new_text_max_bytes", "target_max_bytes", "max_diff_lines"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        hunks.changed_line_cap(0, self.max_changed_ratio)  # validates the ratio


class InvalidEdit(Exception):
    """The edit fails a rule. ``rule`` is from ``RULES``; ``detail`` never holds ``new`` text."""

    def __init__(self, rule: str, detail: str, pair: int | None = None) -> None:
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail
        self.pair = pair
        """Zero-based index of the offending pair, when one is to blame."""


class TargetRefused(Exception):
    """The target bytes are not editable text; ``rule`` is from ``TARGET_RULES``."""

    def __init__(self, rule: str, detail: str) -> None:
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail


@dataclass(frozen=True)
class Target:
    """A decoded target: its text and its line ending (``"\\n"`` or ``"\\r\\n"``)."""

    text: str
    ending: str


@dataclass(frozen=True)
class Span:
    """Where a pair landed: ``pre[start:end]`` was replaced by ``new`` (character offsets).

    #15 (changed-line counter, hunks) and #16 (markdown line forms) build on these.
    """

    start: int
    end: int
    new: str


@dataclass(frozen=True)
class EditResult:
    """A successful edit: the new bytes, their hash and the pair spans in target order."""

    post: bytes
    post_sha256: str
    spans: tuple[Span, ...]
    diff: hunks.Diff = field(default_factory=lambda: hunks.Diff((), 0, 0, 0, 0))
    """The bounded counts and unified hunks (``hunks.diff_spans``); also what #16 and #17 read."""
    max_changed_lines: int = 0
    """The effective changed-line cap: ``request.json.limits.max_changed_lines``."""
    warnings: tuple[str, ...] = ()
    """Closed warning names from this module: ``changed_share_above_half_cap``."""
    trust_key_changed: bool = False
    structured: parse.StructuredCheck = field(default_factory=lambda: parse.StructuredCheck(False))

    @property
    def changed_lines(self) -> int:
        return self.diff.changed_lines

    @property
    def changed_ratio(self) -> float:
        return self.diff.changed_ratio

    @property
    def hunks(self) -> tuple[hunks.Hunk, ...]:
        return self.diff.hunks

    @property
    def diff_lines(self) -> int:
        return self.diff.diff_lines


# --- the target -------------------------------------------------------------------------------


def line_ending(text: str) -> str:
    """``"\\n"`` or ``"\\r\\n"`` for a consistent text (no newline at all counts as LF).

    Raises ``TargetRefused`` for a bare CR or for mixed endings.
    """
    lf = text.count("\n")
    crlf = text.count("\r\n")
    if text.count("\r") != crlf:
        raise TargetRefused("bare_cr", "the text holds a CR that is not part of a CRLF")
    if lf == crlf and lf > 0:
        return "\r\n"
    if crlf == 0:
        return "\n"
    raise TargetRefused("mixed_line_endings", "the text mixes LF and CRLF line endings")


def decode_target(raw: bytes, *, max_bytes: int) -> Target:
    """Decode target bytes: UTF-8, no NUL, at most ``max_bytes``, one consistent line ending."""
    if len(raw) > max_bytes:
        raise TargetRefused("target_too_large", f"the target is over {max_bytes} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TargetRefused("not_utf8", "the target is not valid UTF-8") from None
    if "\x00" in text:
        raise TargetRefused("nul_byte", "the target holds a NUL byte")
    return Target(text=text, ending=line_ending(text))


# --- per-pair checks --------------------------------------------------------------------------


def _check_new_line_ending(new: str, ending: str, index: int) -> None:
    if ending == "\n":
        bad = "\r" in new
    else:
        bad = _BARE_LF.search(new) is not None or _BARE_CR.search(new) is not None
    if bad:
        which = "LF" if ending == "\n" else "CRLF"
        raise InvalidEdit("line_ending", f"new does not use the target's {which} endings", index)


def refused_char(ch: str) -> bool:
    """A control, format, private-use, surrogate, unassigned, separator or listed invisible
    character (LF, CR and tab included: the callers decide which of those they allow)."""
    return unicodedata.category(ch) in REFUSED_CATEGORIES or ord(ch) in INVISIBLE


def _refused(ch: str) -> bool:
    if ch in ("\t", "\n", "\r"):  # CR was already checked against the target's ending
        return False
    return refused_char(ch)


def _check_new_chars(new: str, index: int) -> None:
    for offset, ch in enumerate(new):
        if _refused(ch):
            raise InvalidEdit("refused_char", f"U+{ord(ch):04X} at offset {offset}", index)


def _locate(text: str, old: str, index: int) -> int:
    start = text.find(old)
    if start < 0:
        raise InvalidEdit("old_not_found", "old does not occur in the target", index)
    if text.find(old, start + 1) >= 0:  # overlapping occurrences count as another place
        raise InvalidEdit("old_not_unique", "old occurs more than once in the target", index)
    return start


def _check_pairs(pairs: Sequence[Pair], limits: EditLimits, mode: Mode) -> None:
    if not pairs:
        raise ValueError("pairs must not be empty")
    for pair in pairs:
        if not isinstance(pair.old, str) or not isinstance(pair.new, str):
            raise TypeError("old and new must be strings")
    if mode == "draft":
        if len(pairs) > limits.max_pairs:
            raise InvalidEdit("too_many_pairs", f"more than {limits.max_pairs} pairs")
        chars = sum(len(pair.new) for pair in pairs)
        # every character is at least one byte, so this bound needs no encoding of huge text
        if chars > limits.new_text_max_bytes:
            raise InvalidEdit("too_large", f"new text is over {limits.new_text_max_bytes} bytes")
        size = sum(len(pair.new.encode("utf-8", "surrogatepass")) for pair in pairs)
        if size > limits.new_text_max_bytes:
            raise InvalidEdit("too_large", f"new text is over {limits.new_text_max_bytes} bytes")
    seen: set[str] = set()
    for index, (old, new) in enumerate(pairs):
        if old == "":
            raise InvalidEdit("old_not_found", "old is empty", index)
        if old == new:
            raise InvalidEdit("old_equals_new", "old and new are identical", index)
        if old in seen:
            raise InvalidEdit("old_not_unique", "the same old appears in two pairs", index)
        seen.add(old)


def _too_long_to_screen(text: str) -> bool:
    """The screen's own length bounds (``MAX_TEXT_CHARS``, and twice that after NFKC)."""
    if len(text) > secrets.MAX_TEXT_CHARS:
        return True
    return len(unicodedata.normalize("NFKC", text)) > 2 * secrets.MAX_TEXT_CHARS


def _screen(
    pairs: Sequence[Pair], env: Mapping[str, str], mask_env: Sequence[str], home: str
) -> None:
    for index, pair in enumerate(pairs):
        if _too_long_to_screen(pair.new):  # refused, never passed unscreened
            raise InvalidEdit("too_large", "new text is too long to screen", index)
        hit = secrets.screen(pair.new, env=env, mask_env=mask_env, home=home)
        if hit is not None:
            raise InvalidEdit(secrets.RULE, f"new matches a secret rule ({hit.kind})", index)


# --- result checks ----------------------------------------------------------------------------


def _check_final_newline(pre: str, post: str, spans: Sequence[Span]) -> None:
    """The final-newline state holds unless a pair's ``old`` reaches the end of the target.

    With non-empty ``old`` and disjoint spans, only a span ending at the end can change the last
    character, so this is a safety net for the splice logic and for later extensions (#15, #16).
    """
    if pre.endswith("\n") == post.endswith("\n"):
        return
    if any(span.end == len(pre) for span in spans):
        return
    raise InvalidEdit("final_newline", "the final newline was added or removed")


def _check_post_text(pre: str, post: str, ending: str, spans: Sequence[Span]) -> None:
    if pre.startswith(BOM) != post.startswith(BOM):
        raise InvalidEdit("refused_char", "a byte-order mark was added or removed")
    try:
        post_ending = line_ending(post)
    except TargetRefused as exc:
        raise InvalidEdit("line_ending", f"the result has {exc.rule}") from None
    if post.count("\n") > 0 and post_ending != ending:
        raise InvalidEdit("line_ending", "the result changes the line ending")
    _check_final_newline(pre, post, spans)


def apply_pairs(
    pre: bytes,
    pairs: Sequence[Pair | tuple[str, str]],
    *,
    name: str,
    limits: EditLimits,
    env: Mapping[str, str],
    mask_env: Sequence[str] = (),
    home: str,
    mode: Mode = "draft",
    expected_post_sha256: str | None = None,
    budget: parse.ParseBudget | None = None,
) -> EditResult:
    """Validate ``pairs`` against the target bytes ``pre`` and apply them.

    ``mode`` is ``"draft"`` for propose and edit (every rule) or ``"accept"`` (the integrity rules
    only: the cap rules are skipped; pass ``expected_post_sha256`` to get ``post_mismatch``).
    ``name`` is the target's base name (it picks the structured rule), ``env``, ``mask_env`` and
    ``home`` feed the secret screen. ``budget`` bounds and shares structured parses; one per
    command (propose, edit and accept each pass their own). Raises ``InvalidEdit`` for a rule
    failure and ``TargetRefused`` for an unusable target; ``ValueError`` and ``TypeError`` are
    programmer errors (no pairs, bad ``mode``, non-string text).
    """
    if mode not in ("draft", "accept"):
        raise ValueError(f"mode must be 'draft' or 'accept', got {mode!r}")
    items = [pair if isinstance(pair, Pair) else Pair(*pair) for pair in pairs]
    target = decode_target(pre, max_bytes=limits.target_max_bytes)
    _check_pairs(items, limits, mode)

    located = [(_locate(target.text, pair.old, i), i) for i, pair in enumerate(items)]
    located.sort()
    spans: list[Span] = []
    previous_end = 0
    for start, i in located:
        end = start + len(items[i].old)
        if start < previous_end:
            raise InvalidEdit("overlap", "two pairs overlap in the target", i)
        previous_end = end
        spans.append(Span(start, end, items[i].new))

    # the precheck runs before any character, ending or parse check and before any counting; the
    # olds are located in the target by now and the news are capped, so this work is bounded
    if not hunks.pairs_within_line_bounds(
        [(target.text[s.start : s.end], s.new) for s in spans], limits.max_diff_lines
    ):
        raise InvalidEdit("diff_too_long", "the pairs hold more lines than the diff limit allows")

    for i, pair in enumerate(items):
        _check_new_line_ending(pair.new, target.ending, i)
        _check_new_chars(pair.new, i)
    _screen(items, env, mask_env, home)

    pieces: list[str] = []
    cursor = 0
    for span in spans:
        pieces.append(target.text[cursor : span.start])
        pieces.append(span.new)
        cursor = span.end
    pieces.append(target.text[cursor:])
    post_text = "".join(pieces)
    post = post_text.encode("utf-8")  # characters were checked: no lone surrogate can reach here
    if mode == "draft" and len(post) > limits.target_max_bytes:
        raise InvalidEdit("too_large", f"the result is over {limits.target_max_bytes} bytes")
    _check_post_text(target.text, post_text, target.ending, spans)

    structured = parse.check_structured(
        name, target.text, post_text, max_bytes=limits.target_max_bytes, budget=budget
    )
    if structured.rule is not None:
        raise InvalidEdit(structured.rule, structured.detail)
    diff = hunks.diff_spans(target.text, spans)
    cap = hunks.changed_line_cap(diff.pre_lines, limits.max_changed_ratio)
    if mode == "draft" and diff.changed_lines > cap:
        raise InvalidEdit("ratio", f"{diff.changed_lines} changed lines, the cap is {cap}")
    # the diff length is checked at accept too (the caller reports it there as too_large)
    if diff.diff_lines > limits.max_diff_lines:
        raise InvalidEdit(
            "diff_too_long", f"the rendered diff is over {limits.max_diff_lines} lines"
        )
    if diff.max_line_bytes > hunks.MAX_HUNK_LINE_BYTES:
        raise InvalidEdit("diff_too_long", f"a hunk line is over {hunks.MAX_HUNK_LINE_BYTES} bytes")
    warnings = ("changed_share_above_half_cap",) if 2 * diff.changed_lines > cap else ()
    if mdrule.is_markdown(name):  # draft and accept run this same call (an integrity rule)
        violation = mdrule.check(target.text, post_text, diff)
        if violation is not None:
            raise InvalidEdit(violation.rule, violation.detail)

    digest = hashlib.sha256(post).hexdigest()
    if expected_post_sha256 is not None and digest != expected_post_sha256:
        raise InvalidEdit("post_mismatch", "the result hash differs from the stored post_sha256")
    return EditResult(
        post=post,
        post_sha256=digest,
        spans=tuple(spans),
        diff=diff,
        max_changed_lines=cap,
        warnings=warnings,
        trust_key_changed=structured.trust_key_changed,
        structured=structured,
    )
