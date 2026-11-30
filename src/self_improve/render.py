"""The injective display escape, the diff display and the review view.

See docs/interface.md, Review view.

Pure functions of text: no I/O, no clock, no subprocess. What a person reads before confirming an
edit is built here and only here; ``hunks.py`` counts and cuts hunks, ``parse.py`` and ``edit.py``
escape nothing, and ``#21`` and ``#33`` reuse this module instead of writing a second escape.

The escape (one alphabet, ASCII only, so one character is one column):

=====================  ==========================================================
input                  output
=====================  ==========================================================
``\\``                 ``\\\\`` (always)
TAB, CR                ``\\t``, ``\\r``
LF                     ``\\x0a`` in a single-line field; in a multi-line field the
                       real line break (the field is split into lines first)
other C0, DEL          ``\\xNN`` (lowercase hex)
U+0080 to U+FFFF       ``\\uXXXX``  (C1, bidi marks, zero-width, BOM, U+2028/9,
                       lone surrogates, non-characters, variation selectors,
                       combining marks: every one is visible as its code point)
above U+FFFF           ``\\UXXXXXXXX``
the last space of a    ``\\s``
rendered line
everything else        itself (printable ASCII 0x20 to 0x7e)
=====================  ==========================================================

Every backslash is doubled, so a backslash in the output always starts one of the tokens above and
the decoder is a fixed table. The decoder is strict (it accepts exactly what the encoder
produces), so ``unescape(escape(x)) == x`` and ``escape(unescape(y)) == y`` on its domain.

A cut is marked with ``\\<cut: ...>``. ``\\<`` is not a token: a ``\\<`` preceded by an even number
of backslashes (an unpaired ``\\<``) never occurs in escaped text, because a content backslash is
always the first half of a doubled pair (content ``\\<`` shows as ``\\\\<``). The tool-written
marker is the unpaired one, so content cannot forge it, and it names how much was not shown. The
same unpaired ``\\<none>`` stands for an absent value.

Frame: section headings and header lines start in column 0 and are written by this module; every
line of untrusted text sits behind the gutter ``| `` and is escaped, so no content can start a
heading, a hunk header or a delimiter of the view.

Homoglyphs and visually similar letters are not detected (documented limitation): the escape shows
every non-ASCII character as its code point, but two different ASCII or code-point spellings of a
look-alike are the reviewer's to read.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from . import idgrammar
from .hunks import MAX_HUNK_LINE_BYTES, Diff

FIELD_LINE_CHARS = MAX_HUNK_LINE_BYTES
"""A line of a multi-line model field longer than this many characters is cut (marked)."""

SHORT_FIELD_CHARS = 1000
"""A single-line value (a path, an id) longer than this many characters is cut (marked)."""

TITLE_CHARS = 200
"""A cited finding title longer than this many characters is cut (marked)."""

GUTTER = "| "
ABSENT = "\\<none>"

WARNINGS = (
    "changed_share_above_half_cap",
    "trust_key_changed",
    "retro_redacted",
    "weaker_apply_guarantee",
    "last_revision_failed",
    "context_truncated",
    "context_skipped",
)
"""The closed warning names of the review view."""

TIERS = ("ordinary", "sensitive", "refused")
"""The closed tier names (``schemas/defs.json`` ``tier``)."""

PLAN_TIERS = ("ordinary", "sensitive")
"""The tiers a plan can have (``schemas/defs.json`` ``plan_tier``); a refused target has no plan."""

_NEEDS_ESCAPE = re.compile(r"[^ -\[\]-~]")
_TOKEN = re.compile(r"\\(?:[\\trs]|x[0-9a-f]{2}|u[0-9a-f]{4}|U[0-9a-f]{8})")
_FIXED = {"\\": "\\\\", "\t": "\\t", "\r": "\\r", "\n": "\\x0a"}
_FIXED_DECODE = {"\\": "\\", "t": "\t", "r": "\r", "s": " "}


# --- the escape -------------------------------------------------------------------------------


def _token(match: re.Match[str]) -> str:
    char = match.group()
    fixed = _FIXED.get(char)
    if fixed is not None:
        return fixed
    code = ord(char)
    if code < 0x80:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _escape_one_line(text: str) -> str:
    out = _NEEDS_ESCAPE.sub(_token, text)
    if text.endswith(" "):
        out = out[:-1] + "\\s"
    return out


def escape_line(text: str) -> str:
    """Escape a single-line field: LF is ``\\x0a`` and the last space of the field is ``\\s``."""
    return _escape_one_line(text)


def escape_text(text: str) -> str:
    """Escape a multi-line field: split on LF, escape each line (the last space of each line is
    ``\\s``) and join with real line breaks."""
    return "\n".join(_escape_one_line(part) for part in text.split("\n"))


def _decode_one_line(text: str) -> str:
    out: list[str] = []
    pos = 0
    while pos < len(text):
        if text[pos] != "\\":
            nxt = text.find("\\", pos)
            nxt = len(text) if nxt < 0 else nxt
            out.append(text[pos:nxt])
            pos = nxt
            continue
        match = _TOKEN.match(text, pos)
        if match is None:
            raise ValueError(f"not an escape token at offset {pos}")
        token = match.group()
        kind = token[1]
        if kind in _FIXED_DECODE:
            out.append(_FIXED_DECODE[kind])
        else:
            out.append(chr(int(token[2:], 16)))
        pos = match.end()
    return "".join(out)


def unescape_line(text: str) -> str:
    """The strict inverse of ``escape_line``; ``ValueError`` for anything it does not produce."""
    result = _decode_one_line(text)
    if escape_line(result) != text:
        raise ValueError("not canonical escape output")
    return result


def unescape_text(text: str) -> str:
    """The strict inverse of ``escape_text``; ``ValueError`` for anything it does not produce."""
    result = "\n".join(_decode_one_line(part) for part in text.split("\n"))
    if escape_text(result) != text:
        raise ValueError("not canonical escape output")
    return result


# --- marked cuts --------------------------------------------------------------------------------


def cut_marker(count: int, unit: str) -> str:
    """The marker for ``count`` hidden ``unit`` (``characters`` or ``lines``)."""
    if isinstance(count, bool) or count < 1 or unit not in ("characters", "lines"):
        raise ValueError("a cut hides at least one character or line")
    return f"\\<cut: {count} more {unit}>"


def escape_line_cut(text: str, limit: int) -> str:
    """``escape_line`` of at most ``limit`` characters; the rest is a marked cut."""
    if limit < 1:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return escape_line(text)
    return escape_line(text[:limit]) + cut_marker(len(text) - limit, "characters")


def _escape_text_line_cut(line: str) -> str:
    if len(line) <= FIELD_LINE_CHARS:
        return _escape_one_line(line)
    head = _escape_one_line(line[:FIELD_LINE_CHARS])
    return head + cut_marker(len(line) - FIELD_LINE_CHARS, "characters")


def _escape_lines_cut(lines: Sequence[str], max_lines: int) -> list[str]:
    """Escaped lines (each cut at ``FIELD_LINE_CHARS``), at most ``max_lines``, then a marker."""
    if isinstance(max_lines, bool) or max_lines < 1:
        raise ValueError("max_lines must be a positive integer")
    out = [_escape_text_line_cut(x) for x in lines[:max_lines]]
    if len(lines) > max_lines:
        out.append(cut_marker(len(lines) - max_lines, "lines"))
    return out


def escape_text_cut(text: str, max_lines: int) -> str:
    """``escape_text`` of at most ``max_lines`` lines (each cut at ``FIELD_LINE_CHARS``); whatever
    is not shown is a marked cut."""
    return "\n".join(_escape_lines_cut(text.split("\n"), max_lines))


# --- the diff -------------------------------------------------------------------------------------


def diff_display_lines(diff: Diff) -> list[str]:
    """The unified diff as lines without their trailing LF, one per ``Diff.diff_lines`` line.

    A body line is its prefix plus its stored text. A CRLF line keeps its CR (shown ``\\r``); a line
    ended by another line terminator (VT, FF, FS/GS/RS, NEL, U+2028, U+2029) is still one display
    line, its terminator shown as an escape; the no-newline marker follows an unterminated line.
    """
    out: list[str] = []
    for hunk in diff.hunks:
        for raw in hunk.render_lines():
            out.append(raw[:-1] if raw.endswith("\n") else raw)
    return out


def escaped_diff(diff: Diff, max_lines: int | None = None) -> str:
    """The escaped diff string: every line escaped (every backslash doubled, so the no-newline
    marker reads ``\\\\ No newline at end of file``) and ended by a real LF.

    With ``max_lines`` the diff is cut after that many lines and the cut is marked; with ``None``
    nothing is cut (the ``show --diff --json`` string; the caller has already refused a diff over
    ``display.max_lines``). A line is never cut in either mode: a hunk line the limit accepts (at
    most ``MAX_HUNK_LINE_BYTES`` bytes of text with its terminator) is shown whole, and a longer
    one is refused before a diff exists, so the two modes show every line identically.
    """
    lines = diff_display_lines(diff)
    if max_lines is None:
        return "".join(_escape_one_line(x) + "\n" for x in lines)
    if isinstance(max_lines, bool) or max_lines < 1:
        raise ValueError("max_lines must be a positive integer")
    out = [_escape_one_line(x) for x in lines[:max_lines]]
    if len(lines) > max_lines:
        out.append(cut_marker(len(lines) - max_lines, "lines"))
    return "".join(x + "\n" for x in out)


# --- the review view ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReviewInput:
    """Everything the review view shows, as the caller read it from the stored row.

    ``diff`` is ``None`` unless the proposal has ``replacements`` (per-state content rule).
    ``None`` for a text field or a hash means absent.
    """

    proposal_id: str
    retro_id: str
    candidate_id: str
    target_path: str | None
    tier: str | None
    risk: str
    revision: int
    state: str
    pre_sha256: str | None
    plan_sha256: str | None
    rationale: str | None
    candidate_text: str
    findings: Sequence[tuple[str, str]]
    """Cited findings as ``(id, title)``."""
    diff: Diff | None
    warnings: Sequence[str]
    max_lines: int
    """``display.max_lines``: the longest diff or text field shown before a marked cut."""


def _one(value: str | None, limit: int = SHORT_FIELD_CHARS) -> str:
    return ABSENT if value is None else escape_line_cut(value, limit)


def _gutter(lines: Sequence[str]) -> list[str]:
    return [GUTTER + x if x else GUTTER.rstrip() for x in lines]


def _check_warnings(warnings: Sequence[str]) -> None:
    for name in warnings:
        if name not in WARNINGS:
            raise ValueError(f"unknown warning {name!r}")


def _id(value: str, regex: re.Pattern[str], name: str) -> str:
    if not isinstance(value, str) or regex.fullmatch(value) is None:
        raise ValueError(f"{name} is not a valid id")
    return value


def _tier(value: str | None) -> str | None:
    if value is not None and value not in TIERS:
        raise ValueError(f"unknown tier {value!r}")
    return value


def _int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def review_view(view: ReviewInput) -> str:
    """The Review view text: header, rationale, candidate, findings, diff (when present) and
    warnings. Ends with a newline. Every untrusted string goes through the escape."""
    _check_warnings(view.warnings)
    if view.state not in idgrammar.STATES:
        raise ValueError(f"unknown state {view.state!r}")
    findings = [(_id(i, idgrammar.FINDING_RE, "finding id"), title) for i, title in view.findings]
    out = [
        f"proposal: {_one(view.proposal_id)}",
        f"retro: {_id(view.retro_id, idgrammar.RETRO_ID_RE, 'retro id')}",
        f"candidate: {_id(view.candidate_id, idgrammar.CANDIDATE_RE, 'candidate id')}",
        f"target: {_one(view.target_path)}",
        f"tier: {_one(_tier(view.tier))}",
        f"risk: {_one(view.risk)} (tool-written)",
        f"revision: {_int(view.revision, 'revision')}",
        f"state: {_one(view.state)}",
        f"pre-image: {_one(None if view.pre_sha256 is None else view.pre_sha256[:12])}",
        f"plan: {_one(view.plan_sha256)}",
        "== model text: rationale ==",
    ]
    if view.rationale is None:
        out.append(GUTTER + ABSENT)
    else:
        out += _gutter(_escape_lines_cut(view.rationale.split("\n"), view.max_lines))
    out.append("== model text from retro: candidate ==")
    out += _gutter(_escape_lines_cut(view.candidate_text.split("\n"), view.max_lines))
    out.append("== model text from retro: cited findings ==")
    if not findings:
        out.append(GUTTER + ABSENT)
    for finding_id, title in findings:
        out.append(f"{GUTTER}{finding_id}: {escape_line_cut(title, TITLE_CHARS)}")
    if view.diff is not None:
        d = view.diff
        out.append(
            f"== diff: +{d.added} -{d.removed} lines, changed share {d.changed_ratio:.1%} "
            f"of {d.pre_lines} lines, {d.diff_lines} diff lines =="
        )
        out += _gutter(escaped_diff(d, view.max_lines).split("\n")[:-1])
    out.append("== warnings ==")
    out += [GUTTER + x for x in view.warnings] or [GUTTER + "none"]
    return "\n".join(out) + "\n"


def confirmation_summary(
    tier: str, added: int, removed: int, warnings: Sequence[str], plan_sha256: str
) -> str:
    """The one line directly above the prompt: tier, ``+added -removed``, warnings and the first
    12 hex characters of the plan hash."""
    _check_warnings(warnings)
    if tier not in PLAN_TIERS:
        raise ValueError(f"unknown tier {tier!r}")
    if not re.fullmatch(r"[0-9a-f]{12,64}", plan_sha256):
        raise ValueError("plan_sha256 must be lowercase hex")
    names = ", ".join(warnings) or "none"
    return (
        f"tier {tier}; +{_int(added, 'added')} "
        f"-{_int(removed, 'removed')}; warnings: {names}; plan {plan_sha256[:12]}"
    )
