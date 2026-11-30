"""The injective escape, the diff display and the review view (issue #17).

The security property: what a person confirms cannot hide or spoof content. The escape is checked
against an independent inverse over seeded random strings from a hostile alphabet, for collisions,
and the diff display is checked by rebuilding the post text from the displayed string alone.
"""

from __future__ import annotations

import dataclasses
import json
import random
import re
from collections.abc import Sequence
from pathlib import Path

import pytest

from self_improve import hunks, idgrammar, render
from self_improve.edit import Span
from tests import timing

SEED = 20260129

# One of each hostile class: C0, DEL, C1, ESC/CSI/OSC/hyperlink text, bidi overrides and isolates,
# zero-width, BOM, line and paragraph separators, VT/FF/FS/NEL, tab, CR, NUL, lone surrogates,
# non-characters, variation selector, stacked combining marks, astral, the escape character.
HOSTILE = [
    "\x00",
    "\x07",
    "\x08",
    "\t",
    "\r",
    "\x0b",
    "\x0c",
    "\x1b",
    "\x1b[2J",
    "\x1b]8;;http://x\x07link\x1b]8;;\x07",
    "\x7f",
    "\x80",
    "\x85",
    "\x9b31m",
    "\u00a0",
    "\u200b",
    "\u200d",
    "\u202e",
    "\u2066",
    "\u2069",
    "\u2028",
    "\u2029",
    "\ufeff",
    "\ud800",
    "\udfff",
    "\ufdd0",
    "\uffff",
    "\ufe0f",
    "e\u0301\u0301\u0301\u0301",
    "\U0001f600",
    "\U0010ffff",
    "\\",
    "\\t",
    "\\x0a",
    "\\s",
    "\\\\",
    "\\u0041",
    "\\<cut: 1 more lines>",
    " ",
    "  ",
    "a",
    "Z",
    "~",
    "\n",
    "\n\n",
    "@@ -1 +1 @@",
    "+x",
    "-x",
    "== diff ==",
    "| ",
]


def random_text(rng: random.Random, max_parts: int = 12) -> str:
    return "".join(rng.choice(HOSTILE) for _ in range(rng.randint(0, max_parts)))


# --- the table ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("\\", "\\\\"),
        ("\t", "\\t"),
        ("\r", "\\r"),
        ("\n", "\\x0a"),
        ("\x00", "\\x00"),
        ("\x1b", "\\x1b"),
        ("\x7f", "\\x7f"),
        ("\x80", "\\u0080"),
        ("\u202e", "\\u202e"),
        ("\ufeff", "\\ufeff"),
        ("\uffff", "\\uffff"),
        ("\ud800", "\\ud800"),
        ("\U00010000", "\\U00010000"),
        ("\U0001f600", "\\U0001f600"),
        ("\U0010ffff", "\\U0010ffff"),
        ("a b", "a b"),
        ("a ", "a\\s"),
        ("a  ", "a \\s"),
        (" ", "\\s"),
        ("", ""),
        ("~", "~"),
    ],
)
def test_escape_line_table(raw: str, shown: str) -> None:
    assert render.escape_line(raw) == shown
    assert render.unescape_line(shown) == raw


def test_colliding_cases_use_the_documented_alphabet() -> None:
    # A literal backslash followed by t, x0a or s is not a tab, LF or trailing space.
    assert render.escape_line("\\t") == "\\\\t"
    assert render.escape_line("\\x0a") == "\\\\x0a"
    assert render.escape_line("\\s") == "\\\\s"
    assert render.escape_line("\t") == "\\t"
    assert render.escape_line("\n") == "\\x0a"
    assert render.escape_line(" ") == "\\s"
    assert len({render.escape_line(x) for x in ("\\t", "\t", "\\x0a", "\n", "\\s", " ")}) == 6
    assert render.escape_line("\\\\t") == "\\\\\\\\t"
    assert render.unescape_line("\\\\\\t") == "\\\t"


def test_multi_line_escape_keeps_line_breaks_and_marks_each_trailing_space() -> None:
    assert render.escape_text("a \nb\t\n \n") == "a\\s\nb\\t\n\\s\n"
    assert render.escape_text("a\n") == "a\n"
    assert render.escape_text("a\n") != render.escape_text("a")
    assert render.unescape_text("a\\s\nb\\t\n\\s\n") == "a \nb\t\n \n"


def test_single_line_field_has_no_line_break_whatever_the_input() -> None:
    shown = render.escape_line("a\nb\r\nc\u2028d\x0b")
    assert "\n" not in shown
    assert shown == "a\\x0ab\\r\\x0ac\\u2028d\\x0b"


def test_every_code_point_class_is_visible_and_ascii() -> None:
    cps = list(range(0x3000)) + list(range(0xD7F0, 0xE100)) + list(range(0xFFF0, 0x10010))
    cps += [0x1F600, 0x10FFFF, 0xE0001, 0xE0100]
    for cp in cps:
        shown = render.escape_line(chr(cp))
        assert shown.isascii()
        assert all(0x20 <= ord(c) < 0x7F for c in shown), hex(cp)
        assert render.unescape_line(shown) == chr(cp)


# --- injectivity and the round trip -------------------------------------------------------------


def test_round_trip_and_no_collisions_on_random_hostile_strings() -> None:
    rng = random.Random(SEED)
    seen_line: dict[str, str] = {}
    seen_text: dict[str, str] = {}
    for _ in range(4000):
        s = random_text(rng)
        e = render.escape_line(s)
        assert render.unescape_line(e) == s
        assert seen_line.setdefault(e, s) == s
        t = render.escape_text(s)
        assert render.unescape_text(t) == s
        assert seen_text.setdefault(t, s) == s


def test_exhaustive_short_strings_over_the_tricky_alphabet_are_collision_free() -> None:
    alphabet = ["\\", "t", "x", "0", "a", "s", " ", "\n", "\t", "u", "\x00", "\u00e9", "<"]
    seen_line: dict[str, str] = {}
    seen_text: dict[str, str] = {}

    def strings(n: int) -> list[str]:
        out = [""]
        frontier = [""]
        for _ in range(n):
            frontier = [p + c for p in frontier for c in alphabet]
            out += frontier
        return out

    for s in strings(4):
        e = render.escape_line(s)
        assert seen_line.setdefault(e, s) == s
        assert render.unescape_line(e) == s
        t = render.escape_text(s)
        assert seen_text.setdefault(t, s) == s
        assert render.unescape_text(t) == s


def test_escaped_output_is_printable_ascii_with_no_forgeable_marker() -> None:
    rng = random.Random(SEED + 1)
    # an unpaired backslash-lt: preceded by an even number of backslashes (the substring itself
    # can occur: content backslash-lt shows as two backslashes then lt)
    odd_backslash_lt = re.compile(r"(?<!\\)(?:\\\\)*\\<")
    for _ in range(2000):
        s = random_text(rng)
        for shown in (render.escape_line(s), render.escape_text(s)):
            assert all(c == "\n" or 0x20 <= ord(c) < 0x7F for c in shown)
            assert odd_backslash_lt.search(shown) is None
            assert render.ABSENT not in shown.replace("\\\\", "")
    # the substring does occur for content that has a backslash before the marker text
    assert render.ABSENT in render.escape_line(render.ABSENT)
    assert odd_backslash_lt.search(render.escape_line(render.ABSENT)) is None


def test_decoder_rejects_everything_the_encoder_does_not_produce() -> None:
    for bad in (
        "\\",
        "\\q",
        "\\x4",
        "\\x41",  # non-canonical: A is its own spelling
        "\\u0041",
        "\\U00000041",
        "\\u00E9",  # uppercase hex
        "\\x0A",
        "\\x0a" + "\n",  # a line break in a single-line field
        "a\\s b",  # \s only at the end of a line
        "\\s\\s",
        "\\U00110000",
        "\\<none>",
        "\x1b[31m",
        "\u202e",
        "tab\there",
        "caf\u00e9",
        "\\u0000",
        "\\x7F",
    ):
        with pytest.raises(ValueError):
            render.unescape_line(bad)
    with pytest.raises(ValueError):
        render.unescape_text("a \nb")  # trailing space not marked
    with pytest.raises(ValueError):
        render.unescape_text("a\\s b")


def test_unescape_inverts_a_token_for_every_code_point_class() -> None:
    assert render.unescape_line("\\ud800\\udfff") == "\ud800\udfff"  # not merged into a pair
    assert render.unescape_line("\\U0001f600") == "\U0001f600"
    assert render.unescape_line("a\\s") == "a "


# --- marked cuts ----------------------------------------------------------------------------------


def test_cut_markers_name_the_hidden_amount_and_cannot_be_forged() -> None:
    assert render.cut_marker(3, "lines") == "\\<cut: 3 more lines>"
    assert render.cut_marker(1, "characters") == "\\<cut: 1 more characters>"
    with pytest.raises(ValueError):
        render.cut_marker(0, "lines")
    forged = render.escape_line("\\<cut: 3 more lines>")
    assert forged == "\\\\<cut: 3 more lines>"
    assert forged != render.cut_marker(3, "lines")


def test_line_cut_is_marked_and_distinct_for_distinct_lengths() -> None:
    shown = render.escape_line_cut("a" * 10, 4)
    assert shown == "aaaa\\<cut: 6 more characters>"
    assert render.escape_line_cut("a" * 11, 4) != shown
    assert render.escape_line_cut("a" * 4, 4) == "aaaa"
    # a trailing space before the cut is still marked, so the cut point stays readable
    assert render.escape_line_cut("ab   cd", 3) == "ab\\s\\<cut: 4 more characters>"
    with pytest.raises(ValueError):
        render.escape_line_cut("x", 0)


def test_text_cut_by_lines_and_by_line_length() -> None:
    text = "\n".join(f"l{i}" for i in range(10))
    shown = render.escape_text_cut(text, 4)
    assert shown == "l0\nl1\nl2\nl3\n\\<cut: 6 more lines>"
    assert render.escape_text_cut("a\nb", 2) == "a\nb"
    long = "x" * (render.FIELD_LINE_CHARS + 5)
    assert render.escape_text_cut(long, 3) == "x" * render.FIELD_LINE_CHARS + (
        "\\<cut: 5 more characters>"
    )
    with pytest.raises(ValueError):
        render.escape_text_cut("a", 0)


# --- the diff ----------------------------------------------------------------------------------


def splice(pre: str, spans: Sequence[Span]) -> str:
    out, cursor = [], 0
    for s in spans:
        out += [pre[cursor : s.start], s.new]
        cursor = s.end
    out.append(pre[cursor:])
    return "".join(out)


_TERMINATORS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def post_from_display(pre: str, shown: str) -> str:
    """Rebuild the post text from the escaped diff string alone, independently of ``hunks``."""
    assert shown.endswith("\n")
    raw = render.unescape_text(shown[:-1])  # the escaped lines, joined by real LFs
    lines = raw.split("\n")
    pre_lines = pre.splitlines(keepends=True)
    out: list[str] = []
    pos = 0
    i = 0
    items: list[tuple[str, str, bool]] = []  # kind, text, terminated
    headers: list[tuple[int, int, int]] = []
    while i < len(lines):
        line = lines[i]
        m = _HEADER.fullmatch(line)
        if m is not None:
            old_start, old_count = int(m[1]), 1 if m[2] is None else int(m[2])
            new_count = 1 if m[4] is None else int(m[4])
            headers.append((old_start, old_count, new_count))
            items.append(("@", line, True))
            i += 1
            continue
        assert line[:1] in (" ", "-", "+"), repr(line)
        kind, content = line[0], line[1:]
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        if nxt == "\\ No newline at end of file":
            items.append((kind, content, False))
            i += 2
            continue
        if content.endswith("\r"):
            text = content + "\n"
        elif content and content[-1] in _TERMINATORS:
            text = content
        else:
            text = content + "\n"
        items.append((kind, text, True))
        i += 1
    h = -1
    for kind, text, _terminated in items:
        if kind == "@":
            h += 1
            old_start, old_count, _ = headers[h]
            start = old_start - 1 if old_count > 0 else old_start
            out += pre_lines[pos:start]
            pos = start
            continue
        if kind == " ":
            assert pre_lines[pos] == text or (pre_lines[pos] == text.rstrip("\n")), "context"
            out.append(pre_lines[pos])
            pos += 1
        elif kind == "-":
            assert pre_lines[pos] == text or (pre_lines[pos] == text.rstrip("\n")), "removed"
            pos += 1
        else:
            out.append(text)
    out += pre_lines[pos:]
    return "".join(out)


def make_diff(pre: str, spans: Sequence[Span]) -> hunks.Diff:
    return hunks.diff_spans(pre, spans)


def test_diff_display_has_one_line_per_counted_diff_line() -> None:
    pre = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj"
    spans = [Span(2, 3, "B\n"), Span(len(pre) - 1, len(pre), "J\u2028")]
    d = make_diff(pre, spans)
    assert len(render.diff_display_lines(d)) == d.diff_lines
    shown = render.escaped_diff(d)
    assert shown.count("\n") == d.diff_lines
    assert shown.isascii()


def test_diff_display_example() -> None:
    pre = "one\ntwo \nthree\n"
    d = make_diff(pre, [Span(4, 9, "2\t\n")])
    assert render.escaped_diff(d) == "@@ -1,3 +1,3 @@\n one\n-two\\s\n+2\\t\n three\n"


def test_no_newline_marker_is_escaped_like_everything_else() -> None:
    d = make_diff("a\nb", [Span(2, 3, "c")])
    shown = render.escaped_diff(d)
    assert shown.endswith("\\\\ No newline at end of file\n")
    assert post_from_display("a\nb", shown) == "a\nc"


def test_rendered_diff_reconstructs_the_result_exactly_property() -> None:
    rng = random.Random(SEED + 2)
    pieces = ["a", "b ", " ", "\t", "\\", "x\\t", "\u202e", "\x1b[0m", "\U0001f600", "é", "@@", "+"]
    ends = ["\n", "\r\n", "\u2028", "\x0b", "\x0c", "\x85", "\u2029", "\x1c"]

    def line() -> str:
        return "".join(rng.choice(pieces) for _ in range(rng.randint(0, 3))) + rng.choice(ends)

    for _ in range(300):
        pre = "".join(line() for _ in range(rng.randint(1, 14)))
        if rng.random() < 0.3:
            pre += "tail"
        spans: list[Span] = []
        cursor = 0
        for _ in range(rng.randint(1, 4)):
            if cursor >= len(pre):
                break
            start = rng.randint(cursor, len(pre) - 1)
            end = rng.randint(start + 1, min(len(pre), start + 12))
            new = rng.choice(["", line(), line() + line(), "z", "z \t"])
            if new.startswith(pre[start:end]) and not new[len(pre[start:end]) :]:
                continue
            spans.append(Span(start, end, new))
            cursor = end
        if not spans:
            continue
        post = splice(pre, spans)
        if pre == post or re.search(r"\r(?!\n)", post):  # the edit rules refuse a bare CR
            continue
        d = make_diff(pre, spans)
        if not d.hunks:
            continue
        assert post_from_display(pre, render.escaped_diff(d)) == post


def test_a_diff_over_max_lines_is_cut_with_a_marker() -> None:
    pre = "".join(f"line {i}\n" for i in range(40))
    spans = [Span(0, 7, "LINE 0"), Span(len(pre) - 8, len(pre) - 1, "LAST")]
    d = make_diff(pre, spans)
    assert d.diff_lines > 5
    shown = render.escaped_diff(d, max_lines=5)
    lines = shown.split("\n")
    assert lines[:-1] == render.escaped_diff(d).split("\n")[:5] + [
        render.cut_marker(d.diff_lines - 5, "lines")
    ]
    assert render.escaped_diff(d, max_lines=d.diff_lines) == render.escaped_diff(d)


@pytest.mark.parametrize(
    "body",
    [
        "b" * (hunks.MAX_HUNK_LINE_BYTES - 1),  # LF-terminated: 1999 + LF = 2000 bytes
        "b" * (hunks.MAX_HUNK_LINE_BYTES - 1) + "\x0b",  # VT-terminated: 1999 + VT
        "b" * (hunks.MAX_HUNK_LINE_BYTES - 3) + "\u2028",  # U+2028 is 3 bytes: 2000 bytes
    ],
)
def test_a_legal_long_diff_line_is_never_cut_in_either_path(body: str) -> None:
    pre = "a\n" + body + "\nc\n"
    d = make_diff(pre, [Span(0, 1, "A")])
    full = render.escaped_diff(d)
    assert "\\<cut: " not in full
    assert render.escaped_diff(d, max_lines=50) == full
    assert render.escaped_diff(d, max_lines=d.diff_lines) == full


def test_an_unterminated_2000_byte_line_is_shown_whole_in_both_paths() -> None:
    pre = "a\n" + "b" * hunks.MAX_HUNK_LINE_BYTES
    d = make_diff(pre, [Span(0, 1, "A")])
    full = render.escaped_diff(d)
    assert "b" * hunks.MAX_HUNK_LINE_BYTES in full
    assert render.escaped_diff(d, max_lines=50) == full
    assert "\\<cut: " not in full


def test_the_diff_cut_in_the_review_view_is_marked_and_guttered() -> None:
    pre = "".join(f"line {i}\n" for i in range(40))
    d = make_diff(pre, [Span(0, 7, "LINE 0"), Span(len(pre) - 8, len(pre) - 1, "LAST")])
    shown = render.review_view(view_for("ready", diff=d, max_lines=4))
    head, _, tail = shown.partition("\n== warnings ==\n")
    diff_part = head.split("\n== diff: ", 1)[1].split("\n", 1)[1].split("\n")
    expected = ["| " + x if x else "|" for x in render.escaped_diff(d).split("\n")[:4]]
    assert diff_part == [*expected, "| " + render.cut_marker(d.diff_lines - 4, "lines")]
    assert diff_part[0].startswith("| @@ ")


def test_hostile_diff_content_cannot_pass_as_a_header_or_marker() -> None:
    pre = "keep\nold\n"
    new = "@@ -1 +1 @@\n+fake\r\n\x1b[2K\\ No newline at end of file\n"
    d = make_diff(pre, [Span(5, 9, new)])
    shown = render.escaped_diff(d)
    body = [x for x in shown.split("\n")[:-1] if not _HEADER.fullmatch(x)]
    real_headers = [x for x in shown.split("\n") if _HEADER.fullmatch(x)]
    assert len(real_headers) == len(d.hunks)
    assert all(x[:1] in (" ", "-", "+", "\\") for x in body)
    assert all(x.startswith("\\\\ No newline") for x in body if x.startswith("\\"))
    assert post_from_display(pre, shown) == "keep\n" + new


def test_diff_golden_hostile_inputs(golden) -> None:  # type: ignore[no-untyped-def]
    pre = "head \n\tindent\r\nplain\n\u202eRLO\nz\n"
    spans = [
        Span(0, 6, "head\u200b \n"),
        Span(pre.index("plain"), pre.index("plain") + 6, "\x1b[31mred\x1b[0m\\t \\x0a\n"),
        Span(pre.index("z"), pre.index("z") + 2, "\ufeffbom\u2028\U0001f600\ud800\x00 "),
    ]
    d = make_diff(pre, spans)
    golden.check("render/hostile_diff.txt", render.escaped_diff(d))


# --- performance: CPU time, no wall clock -------------------------------------------------------


def test_escape_is_linear_on_large_hostile_input() -> None:
    small = ("\x1b[31m\\ \u202e\n" * 2000) + " "
    big = small * 8
    timing.assert_cpu_within_ratio(
        lambda: render.escape_text(big), lambda: render.escape_text(small), factor=24
    )
    timing.assert_cpu_under(lambda: render.unescape_text(render.escape_text(big)))


# --- the review view ----------------------------------------------------------------------------


PRE = "# Review\n\nAlways run tests. \nKeep notes short.\n\nDone.\n"
SPANS = [Span(PRE.index("Always"), PRE.index("Always") + 17, "Run tests first\u202e.")]
HASH = "748b98a0ef5cc4cc99292b43b5c2e57e432cf5e1b3af946ed74340182bf85604"
PLAN = "ce403cb092bf8ef6db4d51da8fa2c76c7f6d774cebedbd0b7aba0af580250191"


def view_for(state: str, **over: object) -> render.ReviewInput:
    resolved = state != "unresolved"
    has_edit = state in ("ready", "stale", "applied", "undone", "failed")
    fields: dict[str, object] = {
        "proposal_id": "sp-k3m7q2xa",
        "retro_id": "ra-qa2b3c4d",
        "candidate_id": "c1",
        "target_path": "/work/skills/review/SKILL.md" if resolved else None,
        "tier": "ordinary" if resolved else None,
        "risk": "high",
        "revision": 1 if has_edit else 0,
        "state": state,
        "pre_sha256": HASH if state in ("ready", "applied", "stale", "undone") else None,
        "plan_sha256": PLAN if state == "ready" else None,
        "rationale": "Tests were skipped in 3 sessions.\nAdd a rule.\t" if resolved else None,
        "candidate_text": "Tell the model to run tests first.\n\\n is not a newline.",
        "findings": [("f1", "Skipped tests \x1b[31m twice"), ("f2", "Long\ttitle ")],
        "diff": make_diff(PRE, SPANS) if has_edit else None,
        "warnings": ["changed_share_above_half_cap", "retro_redacted"] if state == "ready" else [],
        "max_lines": 600,
    }
    fields.update(over)
    return render.ReviewInput(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize("state", idgrammar.STATES)
def test_review_view_golden_per_state(state: str, golden) -> None:  # type: ignore[no-untyped-def]
    shown = render.review_view(view_for(state))
    assert shown.isascii()
    golden.check(f"render/review_{state}.txt", shown)


def test_diff_only_when_replacements_exist() -> None:
    assert "== diff" in render.review_view(view_for("ready"))
    assert "== diff" not in render.review_view(view_for("no_change"))


HEADINGS = (
    "== model text: rationale ==",
    "== model text from retro: candidate ==",
    "== model text from retro: cited findings ==",
    "== warnings ==",
)
HEADER_KEYS = (
    "proposal: ",
    "retro: ",
    "candidate: ",
    "target: ",
    "tier: ",
    "risk: ",
    "revision: ",
    "state: ",
)
HEADER_KEYS += ("pre-image: ", "plan: ")


def test_hostile_content_cannot_forge_the_frame() -> None:
    rng = random.Random(SEED + 3)
    for _ in range(300):
        text = random_text(rng, 30)
        view = view_for(
            "ready",
            rationale=text,
            candidate_text=text + "\n== diff: +0 -0 lines ==\n" + text,
            findings=[("f1", text), ("f2", "== warnings ==")],
            target_path=text,
            risk=text,
        )
        shown = render.review_view(view)
        assert shown.endswith("\n")
        assert shown.isascii()
        assert "\r" not in shown and "\x1b" not in shown
        for line in shown.split("\n")[:-1]:
            if line.startswith("|"):
                assert line == "|" or line.startswith("| ")
            elif line.startswith("== diff: "):
                assert re.fullmatch(r"== diff: \+\d+ -\d+ lines, changed share [\d.]+% .* ==", line)
            else:
                assert line in HEADINGS or line.startswith(HEADER_KEYS), repr(line)
        assert [x for x in shown.split("\n") if x in HEADINGS] == list(HEADINGS)
        assert shown.count("\n== diff: ") == 1


def test_header_values_are_single_line_and_cut_when_huge() -> None:
    shown = render.review_view(view_for("ready", target_path="/p/" + "x" * 5000 + "\n== fake =="))
    target = next(x for x in shown.split("\n") if x.startswith("target: "))
    assert "\\<cut: " in target
    assert "== fake" not in shown


def test_model_text_is_labelled_and_cut_with_a_marker() -> None:
    long = "\n".join(f"r{i}" for i in range(50))
    shown = render.review_view(view_for("ready", rationale=long, max_lines=10))
    assert "| r9\n| \\<cut: 40 more lines>\n" in shown
    shown = render.review_view(view_for("ready", findings=[("f1", "t" * 500)]))
    assert "| f1: " + "t" * render.TITLE_CHARS + "\\<cut: 300 more characters>\n" in shown


def test_review_view_shows_counts_share_and_warnings() -> None:
    d = make_diff(PRE, SPANS)
    shown = render.review_view(view_for("ready"))
    head = f"== diff: +{d.added} -{d.removed} lines, changed share {d.changed_ratio:.1%} of "
    assert head in shown
    assert "| changed_share_above_half_cap\n| retro_redacted\n" in shown
    assert "risk: high (tool-written)" in shown
    assert "pre-image: 748b98a0ef5c\n" in shown
    assert f"plan: {PLAN}\n" in shown


def test_unknown_warning_and_bad_numbers_are_refused() -> None:
    with pytest.raises(ValueError):
        render.review_view(view_for("ready", warnings=["made_up"]))
    with pytest.raises(ValueError):
        render.review_view(view_for("ready", revision=-1))
    with pytest.raises(ValueError):
        render.review_view(view_for("ready", max_lines=0))


def test_closed_sets_match_the_schemas() -> None:
    defs = json.loads((Path(__file__).resolve().parents[1] / "schemas" / "defs.json").read_text())
    enums = defs["$defs"]
    assert tuple(enums["warning"]["enum"]) == render.WARNINGS
    assert set(render.WARNINGS) <= set(enums["output_warning"]["enum"])
    assert tuple(enums["tier"]["enum"]) == render.TIERS
    assert tuple(enums["plan_tier"]["enum"]) == render.PLAN_TIERS
    assert tuple(enums["state"]["enum"]) == idgrammar.STATES


def test_unknown_state_is_refused() -> None:
    for bad in ("ready\nstate: applied", "bogus"):
        view = dataclasses.replace(view_for("ready"), state=bad)
        with pytest.raises(ValueError):
            render.review_view(view)


def test_ids_that_could_forge_a_header_or_a_finding_line_are_refused() -> None:
    for bad in ({"retro_id": "ra-qa2b3c4d candidate: c9"}, {"candidate_id": "c1 tier: refused"}):
        with pytest.raises(ValueError):
            render.review_view(view_for("ready", **bad))
    for fid in ("a: b", "a", "f1: x", "f0", "f51", "f1\n"):
        with pytest.raises(ValueError):
            render.review_view(view_for("ready", findings=[(fid, "t")]))
    shown = render.review_view(view_for("ready"))
    assert "\nretro: ra-qa2b3c4d\ncandidate: c1\n" in shown


def test_a_forged_tier_is_refused() -> None:
    forged = "ordinary; +0 -0; warnings: none; plan 000000000000"
    with pytest.raises(ValueError):
        render.confirmation_summary(forged, 1, 1, [], PLAN)
    with pytest.raises(ValueError):
        render.review_view(view_for("ready", tier=forged))
    for tier in render.PLAN_TIERS:
        assert render.confirmation_summary(tier, 0, 0, [], PLAN).startswith(f"tier {tier}; ")


def test_a_refused_tier_has_no_confirmation_summary() -> None:
    with pytest.raises(ValueError):
        render.confirmation_summary("refused", 0, 0, [], PLAN)
    assert "tier: refused" in render.review_view(view_for("refused", tier="refused"))


def test_confirmation_summary() -> None:
    line = render.confirmation_summary("ordinary", 3, 1, ["retro_redacted"], PLAN)
    assert line == "tier ordinary; +3 -1; warnings: retro_redacted; plan ce403cb092bf"
    assert render.confirmation_summary("sensitive", 0, 0, [], PLAN).count("warnings: none") == 1
    with pytest.raises(ValueError):
        render.confirmation_summary("ordinary", 0, 0, ["nope"], PLAN)
    with pytest.raises(ValueError):
        render.confirmation_summary("ordinary", 0, 0, [], "ZZZ")
    with pytest.raises(ValueError):
        render.confirmation_summary("ordinary", -1, 0, [], PLAN)


def test_homoglyphs_are_not_detected() -> None:
    # Documented limitation: a Cyrillic a is shown as its code point, a Latin look-alike is not
    # flagged; the reviewer reads the diff.
    assert render.escape_line("\u0430") == "\\u0430"
    assert render.escape_line("a") == "a"
    assert "homoglyph" in (render.__doc__ or "").lower()
